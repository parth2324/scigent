#!/bin/sh
# Install scigent from this source checkout (Linux / macOS): Python environment + PostgreSQL.
#
#   1. .venv with scigent[qt] installed (uv if present, else python3 -m venv + pip); re-installed when
#      pyproject.toml changes. Hosts with no PySide6 wheel cannot run the desktop app (exit 1).
#   2. PostgreSQL PG_VERSION + pgvector PGVECTOR_VERSION (packaging/versions.env) into .pgsql/, from
#      conda-forge through a pinned, checksum-verified standalone micromamba: no Docker, no compiler,
#      no sudo. Re-installed when those versions change; a throwaway cluster then proves that
#      CREATE EXTENSION vector works. Skipped when SCIGENT_PG_BIN names your own PostgreSQL.
# Idempotent: a re-run only redoes what changed. ./scigent.sh runs it (--quiet) before every boot;
# the database cluster itself is created on first boot, under your user data directory.
#
# Usage:  ./install.sh [--quiet]          (or: sh install.sh)
# Env:
#   SCIGENT_PYTHON=EXE    base interpreter for .venv (>= 3.12; default: python3.12/3.13/python3)
#   SCIGENT_PG_BIN=DIR    use this PostgreSQL bin dir (17 + pgvector) instead of installing one
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
VENV="$ROOT/.venv"
PY="$VENV/bin/python"
PGSQL="$ROOT/.pgsql"
TOOLS="$ROOT/.pgsql-tools"
QUIET=0
for a in "$@"; do
    case "$a" in
        --quiet) QUIET=1 ;;
        -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
        *) printf 'install: unknown option %s\n' "$a" >&2; exit 2 ;;
    esac
done

note() { printf 'install: %s\n' "$*" >&2; }
die() { note "$*"; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }

# shellcheck source=packaging/versions.env
. "$ROOT/packaging/versions.env"

# ---- 1. Python environment ---------------------------------------------------------------
base_python() {
    for c in "${SCIGENT_PYTHON:-}" python3.12 python3.13 python3.14 python3 python; do
        [ -n "$c" ] || continue
        has "$c" || continue
        if "$c" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
            command -v "$c"
            return 0
        fi
    done
    return 1
}

if [ ! -x "$PY" ]; then
    note "creating .venv"
    if has uv; then
        uv venv --python "$PYTHON_VERSION" "$VENV" >&2
    else
        BASE=$(base_python) || die "Python >= 3.12 not found (set SCIGENT_PYTHON, or install uv: https://docs.astral.sh/uv/)"
        "$BASE" -m venv "$VENV"
    fi
fi
STAMP="$VENV/.scigent-install-stamp"
WANT=$("$PY" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$ROOT/pyproject.toml")
if [ "$(cat "$STAMP" 2>/dev/null || true)" != "$WANT" ]; then
    note "installing scigent into .venv (first run or pyproject.toml changed; torch/docling make this slow)"
    # The desktop window is the only UI and needs PySide6, which has no wheel for every host
    # (glibc < 2.34 on x86_64, < 2.39 on aarch64, musl, unusual Pythons). There is nothing to fall
    # back to: stop (the CLI still works without the extra).
    install_failed() {
        die "installing scigent[qt] failed (exit $1); see the output above. If PySide6 has no wheel for this host the desktop app cannot run here (CLI only: pip install -e .)"
    }
    if has uv; then
        uv pip install --python "$PY" -e "${ROOT}[qt]" >&2 || install_failed $?
    else
        "$PY" -m pip install --upgrade pip >&2
        "$PY" -m pip install -e "${ROOT}[qt]" >&2 || install_failed $?
    fi
    printf '%s' "$WANT" > "$STAMP"
fi

# ---- 2. PostgreSQL + pgvector ------------------------------------------------------------------
PG_WANT="postgresql=$PG_VERSION pgvector=$PGVECTOR_VERSION"
PG_STAMP="$PGSQL/.scigent-pg-stamp"
if [ -n "${SCIGENT_PG_BIN:-}" ]; then
    [ -x "$SCIGENT_PG_BIN/pg_ctl" ] || die "SCIGENT_PG_BIN=$SCIGENT_PG_BIN has no pg_ctl"
    PGBIN=$SCIGENT_PG_BIN
elif [ "$(cat "$PG_STAMP" 2>/dev/null || true)" = "$PG_WANT" ] && [ -x "$PGSQL/bin/pg_ctl" ]; then
    PGBIN="$PGSQL/bin"
else
    case "$(uname -s)-$(uname -m)" in
        Linux-x86_64) PLAT=linux-64 ;;
        Linux-aarch64|Linux-arm64) PLAT=linux-aarch64 ;;
        Darwin-x86_64) PLAT=osx-64 ;;
        Darwin-arm64) PLAT=osx-arm64 ;;
        *) die "no prebuilt PostgreSQL for $(uname -s) $(uname -m); install PostgreSQL $PG_MAJOR + pgvector yourself and set SCIGENT_PG_BIN" ;;
    esac
    fetch() { # url dest
        if has curl; then curl --fail --location --retry 3 --silent --show-error -o "$2" "$1"
        elif has wget; then wget -q -O "$2" "$1"
        else die "curl or wget is needed to download micromamba"; fi
    }
    sha256() { if has sha256sum; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

    MM="$TOOLS/micromamba-$MICROMAMBA_VERSION"
    if [ ! -x "$MM" ]; then
        note "downloading micromamba $MICROMAMBA_VERSION ($PLAT)"
        mkdir -p "$TOOLS"
        URL="https://github.com/mamba-org/micromamba-releases/releases/download/$MICROMAMBA_VERSION/micromamba-$PLAT"
        fetch "$URL" "$MM.part"
        fetch "$URL.sha256" "$MM.sha256"
        expected=$(cut -d' ' -f1 < "$MM.sha256" | tr -d '[:space:]')
        actual=$(sha256 "$MM.part")
        [ "$expected" = "$actual" ] || { rm -f "$MM.part"; die "micromamba checksum mismatch: $actual != $expected"; }
        chmod +x "$MM.part"
        mv "$MM.part" "$MM"
    fi
    note "installing PostgreSQL $PG_VERSION + pgvector $PGVECTOR_VERSION into .pgsql (conda-forge)"
    rm -rf "$PGSQL"   # binaries only: the database cluster lives in your user data directory
    # shellcheck disable=SC2086
    if ! "$MM" create --yes --quiet --root-prefix "$TOOLS/root" --prefix "$PGSQL" \
            --channel conda-forge --override-channels $PG_WANT >&2; then
        rm -rf "$PGSQL"
        die "installing PostgreSQL from conda-forge failed (see above)"
    fi
    "$PY" "$ROOT/packaging/postgres/selftest.py" "$PGSQL/bin" >&2 || { rm -rf "$PGSQL"; die "the installed PostgreSQL failed its self-test (see above)"; }
    printf '%s' "$PG_WANT" > "$PG_STAMP"
    PGBIN="$PGSQL/bin"
fi

if [ "$QUIET" != 1 ]; then
    note "ready: .venv ($("$PY" -c 'import sys; print(sys.version.split()[0])')), PostgreSQL bin $PGBIN"
    note "start scigent with ./scigent.sh (first boot creates the database and asks for credentials)"
fi

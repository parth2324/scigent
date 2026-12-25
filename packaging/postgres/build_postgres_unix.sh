#!/usr/bin/env bash
# Build a relocatable PostgreSQL + pgvector into PREFIX (Linux x86_64/aarch64, macOS arm64/x86_64).
#
#   packaging/postgres/build_postgres_unix.sh <PREFIX> [WORKDIR]
#
# Why build from source: we need pgvector compiled against the exact server we ship, plus the
# server headers/pg_config to do it. Prebuilt "embedded" distributions (zonky, Postgres.app)
# either omit pgxs/headers or are not redistributable as a plain prefix. Source build of the
# server core takes ~3-5 min on a CI runner and is cached by the workflows.
#
# Relocation: PostgreSQL resolves share/ and lib/ relative to its own executable, so the prefix
# can move as long as the dynamic loader can find libpq & friends:
#   Linux : patchelf sets RUNPATH to $ORIGIN-relative paths.
#   macOS : install names rewritten to @rpath + LC_RPATH entries; then ad-hoc re-signed
#           (mandatory on Apple Silicon after install_name_tool edits).
# Configure keeps external deps minimal (no ICU, readline, OpenSSL, LLVM) so the only runtime
# libraries are libc/libm/libz -- all present on any target system.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../versions.env
source "$HERE/../versions.env"

PREFIX="${1:?usage: $0 <PREFIX> [WORKDIR]}"
mkdir -p "$PREFIX"
PREFIX="$(cd "$PREFIX" && pwd)"
WORK="${2:-$PREFIX.work}"
mkdir -p "$WORK"
WORK="$(cd "$WORK" && pwd)"
OS="$(uname -s)"
JOBS="$( (command -v nproc >/dev/null && nproc) || sysctl -n hw.ncpu 2>/dev/null || echo 4)"

if [[ "$OS" == "Darwin" ]]; then
  export MACOSX_DEPLOYMENT_TARGET
fi

fetch() { # url dest
  [[ -f "$2" ]] || curl --fail --location --retry 3 --silent --show-error -o "$2" "$1"
}

sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

# ---- PostgreSQL -------------------------------------------------------------------------------
PG_TARBALL="$WORK/postgresql-$PG_VERSION.tar.bz2"
PG_URL="https://ftp.postgresql.org/pub/source/v$PG_VERSION/postgresql-$PG_VERSION.tar.bz2"
fetch "$PG_URL" "$PG_TARBALL"
fetch "$PG_URL.sha256" "$PG_TARBALL.sha256"
expected="$(cut -d' ' -f1 < "$PG_TARBALL.sha256")"
actual="$(sha256 "$PG_TARBALL")"
[[ "$expected" == "$actual" ]] || { echo "checksum mismatch for $PG_TARBALL: $actual != $expected" >&2; exit 1; }

rm -rf "$WORK/postgresql-$PG_VERSION"
tar -xjf "$PG_TARBALL" -C "$WORK"
pushd "$WORK/postgresql-$PG_VERSION" >/dev/null
./configure \
  --prefix="$PREFIX" \
  --disable-rpath \
  --without-icu \
  --without-readline \
  --without-llvm \
  --without-openssl \
  --with-zlib \
  CFLAGS="-O2"
make -j"$JOBS"
make install
popd >/dev/null

# ---- pgvector ---------------------------------------------------------------------------------
PGV_TARBALL="$WORK/pgvector-$PGVECTOR_VERSION.tar.gz"
fetch "https://github.com/pgvector/pgvector/archive/refs/tags/v$PGVECTOR_VERSION.tar.gz" "$PGV_TARBALL"
echo "pgvector tarball sha256: $(sha256 "$PGV_TARBALL")"
rm -rf "$WORK/pgvector-$PGVECTOR_VERSION"
tar -xzf "$PGV_TARBALL" -C "$WORK"
pushd "$WORK/pgvector-$PGVECTOR_VERSION" >/dev/null
# OPTFLAGS="" : pgvector defaults to -march=native, which would bake the CI CPU's ISA into the binary.
make -j"$JOBS" PG_CONFIG="$PREFIX/bin/pg_config" OPTFLAGS=""
make install PG_CONFIG="$PREFIX/bin/pg_config"
popd >/dev/null

# ---- relocation fixups ------------------------------------------------------------------------
is_macho() { file -b "$1" | grep -q 'Mach-O'; }
is_elf() { file -b "$1" | grep -q 'ELF'; }

if [[ "$OS" == "Linux" ]]; then
  command -v patchelf >/dev/null || { echo "patchelf is required (apt-get install patchelf)" >&2; exit 1; }
  for f in "$PREFIX"/bin/*; do is_elf "$f" && patchelf --set-rpath '$ORIGIN/../lib' "$f"; done
  for f in "$PREFIX"/lib/*.so*; do [[ -L "$f" ]] || { is_elf "$f" && patchelf --set-rpath '$ORIGIN' "$f"; }; done
  for f in "$PREFIX"/lib/postgresql/*.so; do is_elf "$f" && patchelf --set-rpath '$ORIGIN/..' "$f"; done
  strip --strip-unneeded "$PREFIX"/bin/* "$PREFIX"/lib/postgresql/*.so 2>/dev/null || true
elif [[ "$OS" == "Darwin" ]]; then
  fix_macho() { # file rpath
    local f="$1" rp="$2" dep
    if [[ "$f" == *.dylib ]]; then install_name_tool -id "@rpath/$(basename "$f")" "$f"; fi
    while read -r dep; do
      install_name_tool -change "$dep" "@rpath/$(basename "$dep")" "$f"
    done < <(otool -L "$f" | awk 'NR>1 {print $1}' | grep "^$PREFIX/lib/" || true)
    install_name_tool -add_rpath "$rp" "$f" 2>/dev/null || true
    codesign --force --sign - "$f"
  }
  for f in "$PREFIX"/bin/*; do is_macho "$f" && fix_macho "$f" "@executable_path/../lib"; done
  for f in "$PREFIX"/lib/*.dylib; do [[ -L "$f" ]] || { is_macho "$f" && fix_macho "$f" "@loader_path"; }; done
  for f in "$PREFIX"/lib/postgresql/*.dylib "$PREFIX"/lib/postgresql/*.so; do
    [[ -e "$f" ]] && is_macho "$f" && fix_macho "$f" "@loader_path/.."
  done
  if otool -L "$PREFIX"/bin/* "$PREFIX"/lib/*.dylib 2>/dev/null | grep -F "$PREFIX/lib/"; then
    echo "absolute install names remain (listed above)" >&2
    exit 1
  fi
fi

# ---- slim -------------------------------------------------------------------------------------
rm -rf "$PREFIX/share/doc" "$PREFIX/share/man"
find "$PREFIX/lib" -name '*.a' -delete

# ---- self-test from a relocated copy ------------------------------------------------------------
bash "$HERE/selftest_postgres.sh" "$PREFIX"
echo "PostgreSQL $PG_VERSION + pgvector $PGVECTOR_VERSION installed into $PREFIX"

#!/usr/bin/env bash
# Build packaging/build/macos/Scigent.app and Scigent-<version>-macos-<arch>.dmg (host arch).
#
# Signing (all optional; default is an ad-hoc signature, which runs after the user right-clicks
# -> Open once, or `xattr -dr com.apple.quarantine Scigent.app`):
#   MACOS_SIGN_IDENTITY="Developer ID Application: ... (TEAMID)"   sign with hardened runtime
#   MACOS_NOTARY_PROFILE=<keychain profile from `xcrun notarytool store-credentials`>  notarize + staple
#
#   packaging/macos/build_macos.sh [--pg-prefix DIR] [--extras document]
#
# Contents/MacOS/Scigent is compiled from scigent_stub.c (embeds the bundled CPython; the Dock and
# menu bar say "Scigent", Cmd+Q quits cleanly). The app needs macOS >= $MACOS_MIN_VERSION (Qt 6.12).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG="$(cd "$HERE/.." && pwd)"
REPO="$(cd "$PKG/.." && pwd)"
# shellcheck source=../versions.env
source "$PKG/versions.env"
export MACOSX_DEPLOYMENT_TARGET

PG_PREFIX=""
EXTRAS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --pg-prefix) PG_PREFIX="$2"; shift ;;
    --extras) EXTRAS="$2"; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
  shift
done

ARCH="$(uname -m)"
OUT="$PKG/build/macos"
APP="$OUT/Scigent.app"
VERSION="$(python3 -c 'import tomllib,sys;print(tomllib.load(open(sys.argv[1],"rb"))["project"]["version"])' "$REPO/pyproject.toml")"
mkdir -p "$OUT"

if [[ -z "$PG_PREFIX" ]]; then
  PG_PREFIX="$OUT/pgsql-$PG_VERSION-pgvector-$PGVECTOR_VERSION-$ARCH"
  [[ -x "$PG_PREFIX/bin/postgres" ]] || bash "$PKG/postgres/build_postgres_unix.sh" "$PG_PREFIX" "$OUT/pg-work"
fi

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
python3 "$PKG/build_bundle.py" --out "$APP/Contents/Resources" --work "$OUT/work" --pg-prefix "$PG_PREFIX" ${EXTRAS:+--extras "$EXTRAS"}

sed -e "s/@VERSION@/$VERSION/g" -e "s/@MIN_MACOS@/$MACOS_MIN_VERSION/g" "$HERE/Info.plist.in" > "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist"
# Icons are copied before codesign below (a later copy would break the seal).
cp "$APP/Contents/Resources/icons/scigent.icns" "$APP/Contents/Resources/scigent.icns"  # CFBundleIconFile

# ---- Contents/MacOS/Scigent: compiled stub that embeds the bundled CPython (see scigent_stub.c) ----
RES="$APP/Contents/Resources"
PYINC="$(ls -d "$RES"/python/include/python3.* | head -n 1)"
PYVER="$(basename "$PYINC")"                     # e.g. python3.12
LIBPY="$RES/python/lib/lib$PYVER.dylib"
[[ -f "$LIBPY" ]] || { echo "missing $LIBPY (python-build-standalone should ship a shared libpython)" >&2; exit 1; }
clang -O2 -Wall -Wextra -arch "$ARCH" -mmacosx-version-min="$MACOS_MIN_VERSION" \
  -I "$PYINC" "$HERE/scigent_stub.c" -L "$RES/python/lib" -l"$PYVER" \
  -o "$APP/Contents/MacOS/Scigent"
# Point the libpython reference at the bundle, whatever install name python-build-standalone used.
OLD="$(otool -L "$APP/Contents/MacOS/Scigent" | awk '/libpython/ {print $1; exit}')"
install_name_tool -change "$OLD" "@executable_path/../Resources/python/lib/lib$PYVER.dylib" "$APP/Contents/MacOS/Scigent"
otool -L "$APP/Contents/MacOS/Scigent"

# ---- Qt frameworks: canonical layout + one arch ----------------------------------------------------
# The wheel's frameworks are flattened (no symlinks in wheels), which codesign rejects; the wheel is
# also universal2 while this DMG targets $ARCH. See normalize_qt_frameworks.py.
python3 "$HERE/normalize_qt_frameworks.py" "$RES" --arch "$ARCH"

# ---- sign ---------------------------------------------------------------------------------------
# Sign inside-out: every Mach-O (python, .so/.dylib, postgres, the SDK-bundled `claude`) then the
# bundle. Ad-hoc (-) is enough to run on Apple Silicon; Developer ID + runtime is needed to notarize.
IDENTITY="${MACOS_SIGN_IDENTITY:--}"
SIGN_ARGS=(--force --timestamp=none --sign "$IDENTITY")
if [[ "$IDENTITY" != "-" ]]; then
  SIGN_ARGS=(--force --timestamp --options runtime --entitlements "$HERE/entitlements.plist" --sign "$IDENTITY")
fi
while IFS= read -r -d '' f; do
  if [[ "$(file -b "$f")" == *Mach-O* ]]; then codesign "${SIGN_ARGS[@]}" "$f"; fi  # no pipe: grep -q + pipefail races
done < <(find "$APP/Contents/Resources" -type f \( -perm -u+x -o -name '*.so' -o -name '*.dylib' \) -print0)
# Qt ships its libraries as frameworks inside the PySide6 wheel (PySide6/Qt/lib/*.framework): seal each
# bundle after its binary, deepest first (by path DEPTH, not string length), and fail early with a
# clear message if one is still not a valid bundle (the app-level verify would only say "nested code").
while IFS= read -r fw; do
  codesign "${SIGN_ARGS[@]}" "$fw"
  codesign --verify --strict "$fw" || {
    echo "ERROR: codesign rejects the nested framework $fw (layout not canonical? see normalize_qt_frameworks.py)" >&2
    exit 1
  }
done < <(find "$APP/Contents/Resources" -type d -name '*.framework' | awk -F/ '{ print NF "\t" $0 }' | sort -rn | cut -f2-)
codesign "${SIGN_ARGS[@]}" "$APP"
codesign --verify --strict --verbose=2 "$APP"

# ---- smoke the bundle's launcher before packaging -------------------------------------------------
# Through the stub: proves the embedded interpreter starts, finds its stdlib and runs launch.py.
"$APP/Contents/MacOS/Scigent" --dry-run --data-dir "$OUT/work/dryrun-data" >/dev/null
"$APP/Contents/MacOS/Scigent" --version

# ---- dmg ----------------------------------------------------------------------------------------
DMG="$OUT/Scigent-$VERSION-macos-$ARCH.dmg"
STAGE="$OUT/dmg-stage"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
# Optional volume icon: needs SetFile (Xcode command line tools); without it the volume shows the generic disk.
if command -v SetFile >/dev/null 2>&1; then
  cp "$APP/Contents/Resources/scigent.icns" "$STAGE/.VolumeIcon.icns"
  SetFile -a C "$STAGE"
fi
hdiutil create -volname "Scigent" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
rm -rf "$STAGE"
if [[ "$IDENTITY" != "-" ]]; then
  codesign --force --timestamp --sign "$IDENTITY" "$DMG"
  if [[ -n "${MACOS_NOTARY_PROFILE:-}" ]]; then
    xcrun notarytool submit "$DMG" --keychain-profile "$MACOS_NOTARY_PROFILE" --wait
    xcrun stapler staple "$DMG"
  fi
fi
echo "built $DMG"

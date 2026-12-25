#!/usr/bin/env bash
# Build the Linux desktop artifacts:
#   packaging/build/linux/Scigent-<version>-<arch>.AppImage
#   packaging/build/linux/Scigent-<version>-linux-<arch>.tar.gz   (same AppDir; run ./AppRun)
#
# Prereqs: uv, python3 >= 3.11, gcc/make/bison-free PG build deps (zlib1g-dev), patchelf, file,
# curl, and the xcb-util libraries bundled for Qt: libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1
# libxcb-render-util0 libxcb-util1 libxkbcommon-x11-0.
#
#   packaging/linux/build_linux.sh [--pg-prefix DIR] [--extras document]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG="$(cd "$HERE/.." && pwd)"
REPO="$(cd "$PKG/.." && pwd)"
# shellcheck source=../versions.env
source "$PKG/versions.env"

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
OUT="$PKG/build/linux"
APPDIR="$OUT/AppDir"
VERSION="$(python3 -c 'import tomllib,sys;print(tomllib.load(open(sys.argv[1],"rb"))["project"]["version"])' "$REPO/pyproject.toml")"
mkdir -p "$OUT"

if [[ -z "$PG_PREFIX" ]]; then
  PG_PREFIX="$OUT/pgsql-$PG_VERSION-pgvector-$PGVECTOR_VERSION"
  [[ -x "$PG_PREFIX/bin/postgres" ]] || bash "$PKG/postgres/build_postgres_unix.sh" "$PG_PREFIX" "$OUT/pg-work"
fi

rm -rf "$APPDIR"
python3 "$PKG/build_bundle.py" --out "$APPDIR" --work "$OUT/work" --pg-prefix "$PG_PREFIX" ${EXTRAS:+--extras "$EXTRAS"}

# ---- Qt runtime libraries the distro may lack --------------------------------------------------
# PySide6's wheel carries Qt itself but links some X11 helper libraries from the system. Desktop
# distros ship libxcb/libX11/libEGL/fontconfig/libxkbcommon, but the xcb-util family (above all
# libxcb-cursor0, required by Qt >= 6.5's xcb plugin) is often missing, and Qt then aborts with
# "could not load the Qt platform plugin xcb". Bundle those small MIT-licensed libraries next to
# Qt's own (PySide6/Qt/lib is on the xcb plugin's RUNPATH). Build host: apt-get install them first.
QTLIB="$(ls -d "$APPDIR"/python/lib/python3.*/site-packages/PySide6/Qt/lib | head -n 1)"
for lib in libxcb-cursor.so.0 libxcb-icccm.so.4 libxcb-image.so.0 libxcb-keysyms.so.1 \
           libxcb-render-util.so.0 libxcb-util.so.1 libxkbcommon-x11.so.0; do
  src="$(/sbin/ldconfig -p | awk -v l="$lib" '$1 == l { print $NF; exit }')"
  if [[ -n "$src" ]]; then
    cp -L "$src" "$QTLIB/$lib"
  else
    echo "WARNING: $lib not found on the build host; users need it installed (see packaging/README.md)" >&2
  fi
done
# Report anything still unresolved for the X11 plugin (system libraries users must have).
ldd "$APPDIR"/python/lib/python3.*/site-packages/PySide6/Qt/plugins/platforms/libqxcb.so | grep "not found" || true

install -m 0755 "$HERE/AppRun" "$APPDIR/AppRun"
install -m 0644 "$HERE/scigent.desktop" "$APPDIR/scigent.desktop"
# Icons come from the bundle's icons/ (copied from branding/icons by build_bundle.py step_icons).
install -m 0644 "$APPDIR/icons/svg/scigent-tile.svg" "$APPDIR/scigent.svg"
install -m 0644 "$APPDIR/icons/scigent.png" "$APPDIR/scigent.png"   # 512 px; PNG is the safer thumbnail
ln -sf scigent.png "$APPDIR/.DirIcon"                               # the AppImage spec expects a PNG
mkdir -p "$APPDIR/usr/share/icons"
rm -rf "$APPDIR/usr/share/icons/hicolor"
cp -R "$APPDIR/icons/hicolor" "$APPDIR/usr/share/icons/"           # AppImageLauncher, Gear Lever, appimaged
install -m 0755 "$HERE/install-desktop-entry.sh" "$APPDIR/install-desktop-entry.sh"

# Tarball (works without FUSE; extract anywhere and run ./AppRun)
TARBALL="$OUT/Scigent-$VERSION-linux-$ARCH.tar.gz"
tar -C "$OUT" --transform "s,^AppDir,Scigent-$VERSION," -czf "$TARBALL" AppDir
echo "built $TARBALL"

# AppImage
TOOL="$OUT/appimagetool-$ARCH.AppImage"
if [[ ! -x "$TOOL" ]]; then
  curl --fail --location --retry 3 -o "$TOOL" \
    "https://github.com/AppImage/appimagetool/releases/download/$APPIMAGETOOL_VERSION/appimagetool-$ARCH.AppImage"
  chmod +x "$TOOL"
fi
APPIMAGE="$OUT/Scigent-$VERSION-$ARCH.AppImage"
# APPIMAGE_EXTRACT_AND_RUN: appimagetool is itself an AppImage; CI runners lack FUSE.
APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$ARCH" "$TOOL" --no-appstream "$APPDIR" "$APPIMAGE"
echo "built $APPIMAGE"

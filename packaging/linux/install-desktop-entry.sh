#!/bin/sh
# Optional, for the tarball install: add Scigent (and "Stop Scigent") to the desktop menu.
# AppImage users get this from their AppImage integration tool (e.g. Gear Lever/AppImageLauncher).
set -eu
HERE="$(dirname "$(readlink -f "$0")")"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APPS="$DATA/applications"
ICONS="$DATA/icons/hicolor"
mkdir -p "$APPS" "$ICONS"
if [ -d "$HERE/usr/share/icons/hicolor" ]; then
  cp -R "$HERE/usr/share/icons/hicolor/." "$ICONS/"   # 16..512 px PNGs + scalable SVG
else
  mkdir -p "$ICONS/scalable/apps"
  cp "$HERE/scigent.svg" "$ICONS/scalable/apps/scigent.svg"
fi
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -f -t "$ICONS" 2>/dev/null || true
cat > "$APPS/scigent.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Scigent
Comment=Scientific research agent
Exec="$HERE/AppRun"
Icon=scigent
Terminal=false
Categories=Science;Education;
StartupNotify=true
StartupWMClass=scigent
Actions=stop;

[Desktop Action stop]
Name=Stop Scigent
Exec="$HERE/AppRun" --stop
EOF
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" || true
echo "installed $APPS/scigent.desktop"

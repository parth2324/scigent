# Packaging icon map: where the scigent branding goes

Status: analysis and plan, 2026-12-22, against HEAD `7c2fc14` plus the web-removal working tree.

> **Status note (UI phase B, WS6, 2026-12-22).** Implemented with the *real* `branding/icons/` names
> (`svg/scigent-tile*.svg`, `png/scigent-<N>.png`, `template/`, `hicolor/{16,24,32,48,64,96,128,256,512}`,
> `scigent.ico`, `scigent.icns`). The `scigent-app*.svg`, `hicolor/22x22` and `icons/scigent.png` names
> below were never generated; `make_app_icons.py --check` became `branding/tools/sync_runtime_resources.py --check`
> (a byte copy into `scigent/platforms/qt/shell/resources/`, see docs/UI_PHASE_B.md §2.8). The bundle's
> `icons/scigent.png` is a copy of `png/scigent-512.png`. `packaging/make_icons.py` and
> `packaging/assets/scigent.svg` are deleted. The section 4 CI assertions are in `package-*.yml`.
>
> **Artwork note (2026-12-23).** The icon artwork is no longer the indigo tile with a white mark. It is
> the app's black-hole logo (`scigent/platforms/qt/shell/logo_orbit.py`, a still frame, gold) on a
> flat near-black squircle, and a vector small form at 32 px and below. Since the later 2026-12-23 pass
> (user: the taskbar logo "seems unusually brighter") every icon above 32 px is the exact `render_orbit`
> frame at that icon's size, with no lift, rim or sharpening, and the small form's fills are measured from
> the real frame. The `-dark` files are the same artwork. The file names
> and paths are unchanged. Where this document says indigo, `#4F46E5`, white mark or `#0f172a`, read the
> current design in `branding/README.md` ("App icons"). In particular, the section 4 check "corner-inset
> pixel is `#4F46E5`" (centre white) now expects the near-black tile with a gold centre.
Nothing under `packaging/`, `scigent/` or `tests/` was changed for this document. The web-removal
workflow is editing `packaging/**`, so this document names lines by their content, not by number.
Check each anchor again before you edit.

## 1. Current state (from source)

| What | Where it is today | Problem |
|---|---|---|
| Icon source | `packaging/assets/scigent.svg`, a placeholder (navy tile with circles; its own comment says "Placeholder app icon") | Not the brand mark |
| Icon renderer | `packaging/make_icons.py OUT [--svg FILE]` renders one SVG with QtSvg and writes `scigent.png` (512), `scigent.ico` (16, 20, 24, 32, 40, 48, 64, 128, 256) and `scigent.icns` (16 to 1024) | It renders the SVG as is. The brand SVGs use `fill="currentColor"`, which QtSvg paints black. Their viewBox (288.27 x 273.96) is not square, so the result would be slightly squashed. |
| Bundle step | `build_bundle.py` `step_icons()` runs `make_icons.py` into `<bundle>/icons/` and copies `scigent.png` to `<bundle>/app/scigent/platforms/qt/shell/resources/scigent.png` | Only the packaged build gets a real window icon |
| Runtime window icon | `scigent/platforms/qt/shell/icons.py` `app_icon()` looks in `shell/resources/` for `scigent.png`, then `scigent.svg`. If neither is there it draws an "S" monogram on an indigo tile. Used by `app.py` `create_application()`, `main_window.py` (window and about box) and `notifier.py` (tray and badge) | `shell/resources/` does not exist in the repo, so a run from source always shows the monogram |
| Launcher (pre-app) windows | `packaging/launcher/scigent_launcher/qt_shell.py`: `QApplication` is created next to `setDesktopFileName(DESKTOP_FILE_NAME)` and **no `setWindowIcon`**. `_make_splash()` paints the text "Scigent" in bold. | The splash and setup dialog show Qt's default icon. The splash shows typed text, not the wordmark. |
| Windows | `windows/build_windows.ps1` copies `assets\scigent.svg` and `icons\scigent.ico` to the bundle root and copies `icons\scigent.ico` to the stub work dir. `scigent.rc` has `1 ICON "scigent.ico"`. `scigent.iss` has `SetupIconFile={#SourceDir}\scigent.ico`, `UninstallDisplayIcon={app}\Scigent.exe`, and five `[Icons]` rows with `IconFilename: "{app}\scigent.ico"` (two of them have `AppUserModelID: "Scigent.Desktop"`) | The wiring is correct; only the asset is wrong |
| macOS | `macos/build_macos.sh` copies `assets/scigent.svg` to `Contents/Resources/scigent.svg` and copies `Resources/icons/scigent.icns` to `Contents/Resources/scigent.icns`, the line marked `# CFBundleIconFile`. `Info.plist.in` has `<key>CFBundleIconFile</key><string>scigent</string>`. The dmg is a plain `hdiutil create` with no volume icon. | The wiring is correct; only the asset is wrong |
| Linux | `linux/build_linux.sh` installs `assets/scigent.svg` as `$APPDIR/scigent.svg` and runs `ln -sf scigent.svg "$APPDIR/.DirIcon"`. `scigent.desktop` has `Icon=scigent`. `install-desktop-entry.sh` copies `$HERE/scigent.svg` into `~/.local/share/icons/hicolor/scalable/apps/` | No PNGs at fixed sizes. Some docks and AppImage tools want PNGs. |
| CI | `.github/workflows/package-{windows,macos,linux}.yml` only call the build scripts. Nothing checks the icons. | No check that the icon is the brand mark |
| `branding/icons/` | **Does not exist yet.** `branding/` holds only `svg/` (mark, wordmark, logo; all `currentColor`), `source/`, `tools/` and the gitignored `preview/` | Section 2 defines it |

## 2. Target asset set: `branding/icons/` (committed, generated)

One generator produces every OS icon from `branding/svg/scigent-mark.svg`. The outputs are
committed, so builds copy files instead of rendering them, and a run from source gets the same icon.

Composition: a fixed indigo rounded tile with the mark in white. The OS icon must not change with
light or dark mode, and the accent is fixed indigo (`#4F46E5` = `LIGHT.accent`, `#FFFFFF` =
`LIGHT.on_accent` in `rendering/theme.py`; the icon is the same in both schemes, as `icons.py`
already notes). Draw the mark centred, aspect ratio preserved, at about 62% of the tile width. Use
corner radius ≈ 22.5% of the tile, matching the rounder pane style. At 16 and 20 px, scale the mark
to about 76% so the swooshes and dot stay apart.

| File | Contents | Used by |
|---|---|---|
| `branding/icons/scigent-app.svg` | Square 1024 viewBox: tile `#4F46E5`, mark `#FFFFFF`, **colours baked in** (no `currentColor`) | Linux `scalable/apps`, AppImage root icon, run-from-source Qt fallback, the input for every raster below |
| `branding/icons/scigent-app-macos.svg` | Same design on the macOS grid: 1024 canvas, 824 x 824 tile centred (100 px margin), radius ≈ 185 | `.icns` only (macOS expects the margin; Windows and Linux do not) |
| `branding/icons/scigent.ico` | 16, 20, 24, 32, 40, 48, 64, 96, 128, 256. The 256 frame is PNG-compressed; the others may be PNG too (Pillow does this, and Vista+ and rc.exe accept it) | Windows exe resource, shortcuts, installer, uninstall entry |
| `branding/icons/scigent.icns` | 16 to 1024 including @2x, from `scigent-app-macos.svg` | macOS `CFBundleIconFile`, optional dmg volume icon |
| `branding/icons/hicolor/<N>x<N>/apps/scigent.png` for N = 16, 22, 24, 32, 48, 64, 128, 256, 512 | Rasters of `scigent-app.svg` | Linux hicolor theme, AppImage `usr/share/icons`, Qt window icon (multi-size `QIcon`) |
| `branding/icons/hicolor/scalable/apps/scigent.svg` | A copy of `scigent-app.svg` | Linux hicolor scalable |
| `branding/icons/scigent.png` | 512 px (the same file as `hicolor/512x512`) | AppImage root icon (PNG fallback), launcher splash and setup dialogs |

Generator: move `packaging/make_icons.py` to `branding/tools/make_app_icons.py`, or extend it:

1. Read `scigent-mark.svg`. Replace `currentColor` with `#FFFFFF`, the same substitution
   `branding/tools/verify_svgs.py` uses. Wrap the result in a square SVG with the tile `<rect rx=…>`
   and a `<g transform="translate(..) scale(..)">` that fits the mark's viewBox
   (`139.19 308.47 288.27 273.96`) into the target box without distortion. Write
   `scigent-app.svg` and `scigent-app-macos.svg`.
2. Render with `QSvgRenderer`, as `make_icons.render()` already does, at every size above. Render
   each size from vector, never by downscaling one bitmap. At 16 and 20 px, use the larger-mark
   variant.
3. Use Pillow to write the `.ico` (`sizes=` list) and the `.icns` (`images[1024].save(..., "ICNS")`
   from the macOS-grid render).
4. Add `--check`: regenerate into a temporary folder and compare with `branding/icons/` (byte-equal
   for the SVGs; PNG pixels within a small tolerance, because Qt anti-aliasing can differ by 1 LSB
   across platforms). Exit non-zero on drift. CI runs this.
5. Add a `branding/README.md` row for `icons/` (generated, committed, never hand-edited) and the
   command line.

Delete `packaging/assets/scigent.svg` after the switch. The `make_icons.py` default `--svg` and the
three `cp`/`Copy-Item`/`install` lines below are its only consumers.

## 3. Per-platform wiring

### 3.1 Run from source (all OSes)

- The Qt window icon is the only icon you need. In `scigent/platforms/qt/shell/icons.py`
  `app_icon()`, build one `QIcon` from the hicolor PNG set: `addFile()` for each size, so the
  title bar (16/24), the Windows taskbar (24/32), Alt-Tab (48+) and the macOS Dock (256/512) each
  get a size drawn for them. Fall back to `scigent-app.svg`, then to the monogram (keep the
  monogram as the last fallback; `tests/qt/shell/test_shell_app_integration.py` exercises
  `app_icon()`).
- Path resolution: the repo has `branding/` beside `scigent/`, but the bundle copies only `scigent/`
  into `app/` (`step_app`). Pick one rule:
  - **Preferred:** commit the runtime subset under `scigent/platforms/qt/shell/resources/`
    (`scigent-app.svg` and `icons/scigent-<N>.png`), produced by the same generator (its `--check`
    covers both places). Then `app_icon()` needs no packaging help, and `step_icons()` no longer
    has to copy into `app/`.
  - Alternative: `step_app` also copies `branding/icons/` to `app/branding/icons/`, and `app_icon()`
    looks in `<repo or app>/branding/icons/hicolor`.
- The in-app wordmark and mark (title area, about box, splash) come from `branding/svg/*.svg`, with
  `currentColor` replaced by the theme's `text` or `accent` colour when drawn (see
  `branding/README.md`, "Qt"). That belongs to the theme/UI task. The only packaging concern is
  that those SVGs ship inside `app/`, through the same rule as above.
- The launcher (`packaging/launcher/scigent_launcher/qt_shell.py`, at the
  `app.setDesktopFileName(DESKTOP_FILE_NAME)` line): add `app.setWindowIcon(QIcon(<bundle
  root>/icons/scigent.png or the hicolor set))` so the splash, the setup dialog and the error
  `QMessageBox` are branded. `_make_splash()` should paint the wordmark SVG (tinted with
  `WindowText`) in place of the bold "Scigent" text. The launcher must not import `scigent.*`
  before boot, so load from the bundle's `icons/` folder by path.
- Scripts `Scigent.cmd` and `AppRun` with `QT_QPA_PLATFORM=offscreen`, and `python -m scigent ...`
  from source, need nothing else.

### 3.2 Windows

| Slot | File and anchor (by content) | Asset | Change |
|---|---|---|---|
| Exe icon resource (Explorer, the pinned-taskbar fallback, the stub's `MessageBoxW`) | `windows/scigent.rc`: `1 ICON "scigent.ico"` | `branding/icons/scigent.ico` | None in the `.rc`. In `build_windows.ps1`, the line `Copy-Item (Join-Path $bundle "icons\scigent.ico") $stubWork` keeps working if the bundle's `icons/` is filled from `branding/icons/` (3.5) |
| Version resource | `scigent.rc` `VS_VERSION_INFO` (`ProductName "Scigent"` etc.) | none | None. CI already checks `VersionInfo.ProductName -eq "Scigent"` |
| Installer wizard and setup.exe icon | `scigent.iss`: `SetupIconFile={#SourceDir}\scigent.ico` | `scigent.ico` (at the bundle root) | None. It depends on the `build_windows.ps1` line `Copy-Item (Join-Path $bundle "icons\scigent.ico") $bundle  # shortcuts + uninstall entry` |
| Apps & Features / uninstall entry | `scigent.iss`: `UninstallDisplayIcon={app}\Scigent.exe` | The exe's embedded ICO | None. The exe resource is the single source. `{app}\scigent.ico` would also work. |
| Start-menu and desktop shortcuts | `scigent.iss` `[Icons]`: every row's `IconFilename: "{app}\scigent.ico"` | `scigent.ico` | None. Keep `AppUserModelID: "Scigent.Desktop"` on the launch rows, and keep it equal to `WINDOWS_APP_USER_MODEL_ID` in `qt_shell.py` and `scigent/platforms/qt/app.py` (pinned by `test_launcher_ui.py`). Optional: give "Stop Scigent" its own glyph later. Today all rows share the one ICO. |
| Running taskbar button and Alt-Tab | Qt `setWindowIcon(app_icon())` sends WM_SETICON. With the explicit AppUserModelID, a pinned shortcut that matches the AUMID uses the shortcut's `IconFilename` | The hicolor PNG set (runtime) and `scigent.ico` (shortcut) | Both are rendered from `scigent-app.svg`, so pinned and unpinned look the same |
| Bundle-root SVG | `build_windows.ps1`: `Copy-Item (Join-Path $pkg "assets\scigent.svg") $bundle` | `branding/icons/scigent-app.svg` | Point at the new path, or drop it (nothing on Windows reads the root SVG) |
| Portable zip | `tar.exe -a -c -f $zip -C $out "Scigent"` | (the exe resource) | None |
| PyInstaller / `--icon` | **Not used.** The entry is the C stub plus the `.rc`, not PyInstaller | n/a | n/a |

Icon cache: Explorer caches icons by path. After you reinstall over an old build, run
`ie4uinit.exe -show` on Windows 10/11, or sign out and back in. Do this only on test machines; do not
script it into the installer.

### 3.3 macOS

| Slot | File and anchor | Asset | Change |
|---|---|---|---|
| App icon (Finder, Dock, Cmd-Tab, Launchpad) | `Info.plist.in`: `<key>CFBundleIconFile</key><string>scigent</string>`. `build_macos.sh`: the `cp "$APP/Contents/Resources/icons/scigent.icns" "$APP/Contents/Resources/scigent.icns"  # CFBundleIconFile` line | `branding/icons/scigent.icns` (macOS grid) | None in the plist. Copy straight from `$REPO/branding/icons/scigent.icns`, or keep the line if the bundle's `icons/` is filled from branding (3.5). Do not add `CFBundleIconName`: it needs an `Assets.car`, which Xcode's actool builds, and the stub build has neither. |
| Running Dock tile | Qt `setWindowIcon` overrides the Dock tile while the app runs | The hicolor PNG set (256/512) | Use the macOS-grid render on macOS (`sys.platform == "darwin"`) so the running tile keeps the same margins as the bundle icon. Otherwise the Dock tile jumps in size on launch. |
| Stray SVG in Resources | `build_macos.sh`: `cp "$PKG/assets/scigent.svg" "$APP/Contents/Resources/scigent.svg"` | none | Drop it, or point it at `scigent-app.svg`. Nothing reads it. |
| Signing order | The `codesign` block runs after the copies | — | Copy every icon **before** signing. A later copy breaks the seal. The current order is already correct. |
| dmg | `hdiutil create -volname "Scigent" -srcfolder "$STAGE" ...` | Optional: `scigent.icns` as `.VolumeIcon.icns` | Optional: `cp scigent.icns "$STAGE/.VolumeIcon.icns"`, then `SetFile -a C "$STAGE"` (Xcode CLT) before `hdiutil`. You can skip this: the mounted volume then shows the generic disk. |

Icon cache: `touch Scigent.app`, or `killall Dock`, after you replace an icon on a dev machine.

### 3.4 Linux (AppImage and tarball)

| Slot | File and anchor | Asset | Change |
|---|---|---|---|
| AppImage root icon (appimagetool requires `<Icon=value>.{png,svg}` at the AppDir root) | `build_linux.sh`: `install -m 0644 "$PKG/assets/scigent.svg" "$APPDIR/scigent.svg"` | `branding/icons/scigent-app.svg`, plus `scigent.png` (256 or 512) | Install both `scigent.svg` and `scigent.png` at the root. appimagetool takes the first match, and PNG is the safer thumbnail for file managers. |
| `.DirIcon` | `ln -sf scigent.svg "$APPDIR/.DirIcon"` | **PNG** | Point it at `scigent.png`. The AppImage spec and most thumbnailers expect a PNG `.DirIcon`. |
| Desktop entry | `linux/scigent.desktop`: `Icon=scigent`, `StartupWMClass=scigent` | (theme name) | None. Keep `Icon=scigent` as a theme name, not a path. |
| hicolor inside the AppImage (used by AppImageLauncher, Gear Lever and appimaged) | not present | `branding/icons/hicolor/**` | Add: `mkdir -p "$APPDIR/usr/share/icons"; cp -R "$REPO/branding/icons/hicolor" "$APPDIR/usr/share/icons/"` |
| Tarball install (`install-desktop-entry.sh`) | `ICONS=".../icons/hicolor/scalable/apps"` and `cp "$HERE/scigent.svg" "$ICONS/scigent.svg"` | hicolor PNGs + scalable SVG | Copy the whole tree: `cp -R "$HERE/usr/share/icons/hicolor/." "${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/"`, then `gtk-update-icon-cache -f -t "$XDG_DATA_HOME/icons/hicolor" 2>/dev/null || true` |
| Running window (X11 `_NET_WM_ICON`, and the Wayland app_id lookup) | `AppRun` exports `RESOURCE_NAME=scigent`. `qt_shell.py` runs `setDesktopFileName("scigent")` | Qt `setWindowIcon` (X11); the `.desktop` icon (Wayland) | None. On Wayland the compositor uses the `.desktop` Icon, so the hicolor install matters there. |

### 3.5 Build scripts and CI

1. `build_bundle.py` `step_icons()`: **copy** instead of render. Copy `REPO/branding/icons/*`
   (`scigent.ico`, `scigent.icns`, `scigent.png`, `scigent-app.svg`, `hicolor/`) to
   `<bundle>/icons/`. Then every downstream line in sections 3.2 to 3.4 that reads
   `$bundle/icons/scigent.{ico,icns}` keeps working unchanged. Also drop the copy into
   `app/.../shell/resources/scigent.png` if the runtime subset is committed under `scigent/`
   (3.1, preferred). Update the "2b. icons" paragraph of the module docstring to match.
2. Keep the generator out of the build. Builds then do not depend on QtSvg rendering on the build
   host, and the three OSes ship byte-identical icons. Leave the `PySide6.QtSvg` entry in
   `QT_IMPORT_CHECK` alone: the runtime still uses QtSvg.
3. Add a CI step in `qt-ui-tests.yml` (it already installs PySide6 and Pillow) that runs
   `QT_QPA_PLATFORM=offscreen python branding/tools/make_app_icons.py --check`, so a mark edit
   that was not regenerated fails CI.
4. Each `package-*.yml` gets a small assertion step after the build (section 4).
5. `packaging/README.md` (the `icons/` row in the bundle-layout block) and `OPEN_QUESTIONS.md`
   (the **Branding** bullet, which says `assets/scigent.svg` is a placeholder) need updating after
   the switch. They are orientation only, so update them in the same change.
6. `.gitattributes`: mark `branding/icons/**/*.{ico,icns,png}` as `binary`, so EOL normalization
   never touches them. `branding/.gitignore` ignores only `preview/`, so `icons/` will be tracked.

## 4. Verification checklist

### All platforms (from source)
- [ ] `branding/icons/` exists with `scigent.ico`, `scigent.icns`, `scigent.png`, `scigent-app.svg`,
      `scigent-app-macos.svg`, and `hicolor/{16,22,24,32,48,64,128,256,512}x…/apps/scigent.png` plus
      `hicolor/scalable/apps/scigent.svg`.
- [ ] `make_app_icons.py --check` exits 0. No `currentColor` remains in `scigent-app*.svg`
      (`grep -L currentColor`).
- [ ] With `QT_QPA_PLATFORM=offscreen`: `app_icon().availableSizes()` includes 16, 32, 48 and 256,
      and `app_icon().pixmap(64)` is not the monogram. Check that the centre pixel is white and a
      corner-inset pixel is `#4F46E5`.
- [ ] Visual check at 16 px: the two swooshes and the dot are distinct, not a blob.
- [ ] `python -m scigent ...` run from source shows the indigo tile in the title bar and taskbar/Dock.

### Windows
- [ ] `ExtractAssociatedIcon` of `Scigent.exe` (or the Explorer view) shows the brand tile, not
      the placeholder.
- [ ] `(Get-Item Scigent.exe).VersionInfo.ProductName -eq "Scigent"` (existing CI step).
- [ ] The setup.exe file icon and the wizard's top-right icon are the brand tile.
- [ ] Start menu "Scigent", "Stop Scigent", "Scigent setup (credentials)", "Scigent (console)" and
      the optional desktop shortcut all show the tile.
- [ ] Launch from the Start menu, then pin the running window: there is **one** taskbar button
      (no second Python icon), and the pinned and running icons match.
- [ ] Apps & Features / "Installed apps" shows the tile for Scigent.
- [ ] The splash and setup dialog title bars show the tile (needs the launcher `setWindowIcon`).
- [ ] CI: add `if (-not (Test-Path packaging/build/windows/Scigent/scigent.ico)) { throw }`, and
      compare its SHA-256 with `branding/icons/scigent.ico`.

### macOS
- [ ] `plutil -lint` passes (existing step), and `/usr/libexec/PlistBuddy -c "Print CFBundleIconFile"`
      prints `scigent`.
- [ ] `Scigent.app/Contents/Resources/scigent.icns` exists, and its SHA-256 equals
      `branding/icons/scigent.icns`.
- [ ] `iconutil -c iconset scigent.icns -o /tmp/x.iconset` lists 16 to 512 plus @2x
      (`icon_512x512@2x.png` = 1024).
- [ ] `codesign --verify --deep --strict Scigent.app` passes (the icons were copied before signing).
- [ ] Finder, Dock (before and while running: no jump in size), Cmd-Tab and Launchpad show the tile.
- [ ] The mounted dmg shows Scigent.app with the tile (and the volume icon, if you added it).
- [ ] CI: add `test -f "$APP/Contents/Resources/scigent.icns"` and a `shasum -a 256` comparison
      to `package-macos.yml`.

### Linux
- [ ] The AppDir root has `scigent.png`, `scigent.svg` and `scigent.desktop`, and `.DirIcon`
      resolves to a PNG (`file -L AppDir/.DirIcon` reports PNG image data).
- [ ] `AppDir/usr/share/icons/hicolor/256x256/apps/scigent.png` exists.
- [ ] `desktop-file-validate AppDir/scigent.desktop` passes, and `Icon=scigent`.
- [ ] appimagetool runs without the warning "Icon not found".
- [ ] The tarball's `install-desktop-entry.sh` installs `~/.local/share/icons/hicolor/{48x48,256x256,scalable}/apps/scigent.*`
      and the menu entry shows the tile (GNOME and KDE).
- [ ] The running window on X11 (`xprop _NET_WM_ICON` is non-empty) and on Wayland (the dock
      matches the `.desktop` icon through app_id `scigent`) shows the tile, with one dock entry.
- [ ] CI: add `test -f packaging/build/linux/AppDir/usr/share/icons/hicolor/256x256/apps/scigent.png`
      and `file -L packaging/build/linux/AppDir/.DirIcon | grep -q PNG` to `package-linux.yml`.

## 5. Open points

- Tile or bare mark? This plan uses a filled indigo tile with a white mark, because the bare black
  `currentColor` mark disappears on dark taskbars and docks. If the user wants a transparent icon
  with an indigo mark, the generator changes in one place (section 2, step 1). Every slot above stays
  the same.
- A separate glyph for "Stop Scigent" (for example, the tile with a small stop square) is cosmetic
  and needs no new wiring.
- In-app wordmark placement (header, about box, splash) is UI work. It only needs the SVGs to ship
  inside `app/` (3.1).

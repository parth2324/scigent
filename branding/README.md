# scigent branding

The source artwork is `source/scigent_logo_source.png`: the user's original, 1672×941, sha256 `47752a9a…a1002b`. The **adopted master** (user, 2026-12-22) is that artwork with one edit: the wordmark's E is drawn as a serif-style capital **Xi (Ξ)**, with a shorter centred middle bar, down-ticks on the top bar and up-ticks on the bottom bar. That is `master_source()` in `tools/trace_logo.py`. Every SVG here is traced from the master.

| file | use |
|---|---|
| `svg/scigent-mark.svg` | icon only: two opposed swooshes around a dot, forming an "S". Use for app and window icons, favicons and avatars. |
| `svg/scigent-wordmark.svg` | the "SCIΞNT" text only (E drawn as Ξ) |
| `svg/scigent-logo.svg` | horizontal lockup: mark plus wordmark (Ξ), with the original spacing |

## Colour

The geometry carries no colour. Every path uses `fill="currentColor"`, so the colour comes from where the SVG is used:

- **HTML or CSS:** set `color` on the element. With `<img>`, use the file directly; it renders black.
- **Qt:** replace `currentColor` with a hex value before rendering with `QSvgRenderer`. `tools/verify_svgs.py` shows how, and the app's theme module is the place to choose the fill.

The previews (`preview/`, gitignored) show near-black on white and indigo `#818CF8` on dark.

## Style notes

The mark is an "S" made of two tapered, opposed orbital swooshes around a central dot, like a nucleus. The wordmark is a geometric, monoline, wide, all-caps sans with rounded rectangular terminals. Its signature detail is the **E drawn as Ξ** (capital Xi; in physics, the grand canonical partition function): three detached bars, a shorter centred middle bar, and corner ticks pointing inward. At very small sizes (about 16 px) the ticks can blur, so check the mark rather than the wordmark there. The G has a short horizontal crossbar, and the N has a single diagonal. There is no font file: use the SVG, not typed text.

## App icons

`tools/make_icons.py` builds the icon set in `icons/` from the app's own logo: the S as a gold black hole (`scigent/platforms/qt/shell/logo_orbit.py`, one still frame at `STATIC_ANGLE`, the `"warm"` scheme; colours from `theme.LOGO_ORBIT_WARM`). The template and the small form also use the `svg/scigent-mark.svg` geometry. It is deterministic: `icons/SHA256SUMS` lists every output, and a re-run reproduces it byte for byte with the same PySide6 and Pillow versions.

```
QT_QPA_PLATFORM=offscreen python branding/tools/make_icons.py
```

**Design** (user, 2026-12-23: the taskbar logo "should be like a frame from the actual seq, it seems unusually brighter"). Every icon is a true frame of the animation. The tile is a flat superellipse (n = 5, so the corners read as a radius of about 22%) in the render's own near-black (the hole's shadow colour). It has no lift, no rim and no glow. The black hole fills it: the mark fits an inner box with 13% padding on each side. The `-dark` files are the same artwork, kept for packaging's file names. The template is the S silhouette: a black mark on transparent with 6% padding.

**Large sizes (above 32 px).** The frame is rendered with `render_orbit` at each icon's own box size and composited pixel-aligned. There is no resampling and no sharpening, so the icon is exactly what the app paints at that size. A box below `logo_orbit.GAS_MIN_PX` (48 px; the 40, 48 and 64 px icons) would get the untextured lit form. There the frame is rendered at an integer device pixel ratio and box-averaged back, which keeps the same frame and its mean colour. The script prints a brightness report: the mean luminance of the mark region of the 256 px icon against a 256 px `render_orbit` frame on the same background. It fails above a 5% difference (current: 0.392 vs 0.394, 0.6% apart). `svg/scigent-tile{,-dark,-macos}.svg` and the hicolor scalable icon are the vector squircle with the frame rendered at 384 px embedded as an RGBA PNG. It is not a clipped raster of the whole tile, because QtSvg ignores `clip-path` on images, and it is not a palette PNG, because that bands the hole's soft halo. A full run takes about 90 s.

**Small sizes.** At 32 px and below the fibres and the lens cannot survive, so the tile uses `svg/scigent-tile-small.svg`, which is pure vector: the S's two arms, dilated by 1.8% of the tile (stroked in their own colour with round joins); the mark's dot replaced by a dark void; a tilted disk across it (along the S's axis, `logo_orbit.DISK_TILT`, fatter than the render's so it survives at 16 px); and a dark core on the disk. The core is enlarged 1.35× so it reads at 24–32 px. The padding is 11%. The two fills are measured from the real frame: the mean colour of the 256 px frame's arms and of its disk, on the tile colour. So the small icon is as bright as the animation, not the palette's brightest gold. The script also prints a legibility report: the connected components with luminance of at least 35%, for the real frame and for the small form at 16–32 px.

| path | use |
|---|---|
| `icons/svg/scigent-tile.svg` | scalable app icon: flat near-black tile with the real frame embedded |
| `icons/svg/scigent-tile-small.svg` | vector small form for 32 px and below |
| `icons/svg/scigent-tile-dark.svg`, `…-dark-small.svg` | the same artwork as the tile (kept for packaging's file names) |
| `icons/svg/scigent-tile-macos.svg` | macOS Big Sur grid: an 824 px tile inset in a 1024 px canvas |
| `icons/svg/scigent-template.svg` | monochrome template: black S silhouette on transparent |
| `icons/png/scigent-<N>.png`, `scigent-dark-<N>.png` | N = 16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512, 1024. Use for the window and taskbar icon (`QIcon`, adding every size) |
| `icons/template/scigent-<N>Template.png` | N = 16, 18, 22, 32, 36, 44, 64. Use for the macOS menu bar (`QIcon.setIsMask(True)`) and for tray icons |
| `icons/scigent.ico` | Windows: exact bitmaps at 16–256 px (PyInstaller `--icon`, installers) |
| `icons/scigent.icns` | macOS, written by Pillow (`ic07`–`ic14`; from the macOS-grid tile, with the small form at 16 and 32 px) |
| `icons/scigent.iconset/` | the same artwork as an iconset, including the small-form 16 px. On macOS, `iconutil -c icns branding/icons/scigent.iconset` rebuilds a `.icns` that also has the 1x 16 px entry |
| `icons/hicolor/<N>x<N>/apps/scigent.png`, `icons/hicolor/scalable/apps/scigent.svg` | Linux: install into `share/icons/hicolor/` and set `Icon=scigent` in the `.desktop` file |

### Runtime copy and packaging

`tools/sync_runtime_resources.py` (Qt-free; `make_icons.py` runs it at the end) byte-copies the runtime subset into `scigent/platforms/qt/shell/resources/`: `icons/scigent-<N>.png` (N = 16–512), `icons/template/`, and `brand/scigent-{mark,wordmark,logo}.svg` (still `currentColor`), plus a `SOURCES.sha256` manifest. Those files are committed and never hand-edited; `python branding/tools/sync_runtime_resources.py --check` (run in CI) fails on any drift. Packaging copies `icons/` as is (`packaging/build_bundle.py` `step_icons`); no build renders icons.

The contact sheet is `preview/icons_contact_sheet.png` (gitignored). It shows the tile on light, dark-grey and black backgrounds; the 256 px icon beside a 256 px `render_orbit` frame on the tile colour; a 4× pixel zoom of the real frame against the small form at 16/20/24/32 px; the template; and the macOS grid. On pure black the tile edge nearly disappears, and the mark carries it.

## Regenerate

You need potracer (`pip install potracer`), Pillow, numpy, and PySide6 for the check.

```
python branding/tools/trace_logo.py                              # writes svg/scigent-{mark,wordmark,logo}.svg from the master
QT_QPA_PLATFORM=offscreen python branding/tools/verify_svgs.py   # IoU vs the master raster (must be > 0.97) + previews
```

The tracing pipeline:
1. 3× bicubic upscale.
2. Gaussian blur of 1.2 source pixels, to remove compression noise.
3. Threshold at 50%.
4. potrace with alphamax 1.1 and opttolerance 0.35.

Current fidelity: IoU 0.986 against the master raster.

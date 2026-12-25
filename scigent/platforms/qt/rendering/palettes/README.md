# Palette variants

One JSON file per variant, `<name>.json`, loaded by `rendering/theme.py`
(`apply_palette_variant`). A variant lays overrides on top of the built-in palette (the
`LIGHT` / `DARK` `ThemePalette`s and the `STATUS_COLORS` / `STATUS_TEXT_COLORS` /
`FLASH_COLORS` tables in `theme.py`); anything it leaves out keeps the built-in value.

These files are a colour home, like `theme.py`. The colour-literal guard in
`tests/qt/test_theme.py` only scans `*.py`, so hex values are allowed here.

## Selecting a variant

```
SCIGENT_QT_PALETTE=<name>      # e.g. indigo; unset or empty = the built-in palette (unchanged)
```

The variable is read when `theme` is imported and again on every
`app.apply_color_scheme` (only re-applied when its value changed). If the name is unknown or the
file is invalid, the app logs a warning, emits a `RuntimeWarning`, and uses the built-in palette.
`logo_scheme` is read once, when `shell/logo_orbit` is imported.

## Schema

```jsonc
{
  "name": "indigo",                 // required; must equal the file stem; [a-z0-9][a-z0-9_-]*
  "description": "free text",       // optional string
  "logo_scheme": "warm",            // optional: "warm" (gold render) | "accent" (derived from the accent)
  "light": {                        // optional; same shape for "dark"
    "palette": {                    // optional; any ThemePalette field except "dark"
      "accent": "#RRGGBB", "on_accent": "#RRGGBB", "accent_fill": "#RRGGBB",
      "surface": "#RRGGBB", "user_bubble": "#RRGGBB", "code_bg": "#RRGGBB",
      "code_border": "#RRGGBB", "muted": "#RRGGBB", "text": "#RRGGBB", "paper": "#RRGGBB",
      "find_match": "#RRGGBB", "syntax_code": "#RRGGBB", "syntax_alt": "#RRGGBB",
      "doc_base": "#RRGGBB", "doc_text": "#RRGGBB", "window": "#RRGGBB",
      "window_base": "#RRGGBB", "window_alt": "#RRGGBB", "button": "#RRGGBB",
      "tooltip": "#RRGGBB", "placeholder": "#RRGGBB", "disabled": "#RRGGBB"
    },
    "status":      { "running": "#RRGGBB", "needs_you": "#RRGGBB", "done": "#RRGGBB",
                     "failed": "#RRGGBB", "stopped": "#RRGGBB",
                     "warn": "#RRGGBB",
                     "subagent_running": "#RRGGBB", "subagent_failed": "#RRGGBB",
                     "subagent_interrupted": "#RRGGBB", "subagent_done": "#RRGGBB",
                     "subagent_other": "#RRGGBB" },   // dots, borders, flashes, meter fills
    "status_text": { /* the same keys */ },          // the same roles used as TEXT
    "flash":       { "stopping": "#RRGGBB", "started": "#RRGGBB", "finished": "#RRGGBB" }
  },
  "dark": { /* same shape as "light" */ }
}
```

The files are plain JSON, so comments are not allowed in them. Every section and key is optional.
Unknown keys, and colours that are not `#RRGGBB`, are errors. The authoritative key lists are
`theme.PALETTE_SECTIONS`.

**Running follows the accent.** If a scheme overrides `palette.accent` but not
`status.running` / `status_text.running`, those roles take the new accent.

**Subagents roles are derived from the accent.** `subagent_*` colour only the Subagents tab (node
borders in the graph, row edges in the list, the delegation status dot). By default they are computed
from each scheme's accent (`theme.derive_subagent_family`): running is the accent itself; failed,
interrupted and done keep the accent's OKLCH lightness and chroma with the hue turned to a red, a yellow
and a green; other is the accent drained to a grey. Each is then darkened (light) or lightened (dark)
until it reaches 3:1 on `surface` and `window_base` (4.5:1 for `status_text`). The shipped files name
none of them. A file may still set any `subagent_*` key, and that value wins for that role and scheme.
`tests/qt/test_palettes.py` checks their hues (pairwise at least 12 degrees apart; interrupted 40-66,
red, green, grey), that every card border reads on the one card fill, and that the text reads on it.

The window chrome (`window`, `window_base`, `window_alt`, `button`, `tooltip`, `placeholder`,
`disabled`) is only installed when the platform style doesn't follow the scheme itself, such as Fusion
or offscreen in dark mode. A native style keeps its own window colours.

## Checks every variant must pass (`tests/qt/test_palettes.py`)

These checks run automatically on every `*.json` file here, for both schemes, after the variant is
laid on the built-in values:

- **Schema:** the rules above.
- **Body text:** `text` on `surface`, `window_base`, `user_bubble`, `code_bg` and `accent_fill`: at least 4.5:1.
- **Accent as text (links, selected-row labels):** `accent` on `surface`, `window_base` and `code_bg`: at least 4.5:1.
- **Primary button:** `on_accent` on `accent`, and on its hover fill: at least 4.5:1.
- **Secondary text:** `muted` on `surface`: at least 4.0:1, the same bar as the built-in spec.
- **Status text:** every `status_text` role on `surface` and `window_base`: at least 4.5:1.
- **Status dots and borders (non-text):** every `status` role on `surface` and `window_base`: at least 3:1,
  rounded to one decimal. The built-in light amber is 2.97:1 on `surface`, so it passes.
- **Distinct attention colour:** `status.running` (the accent) and `status.needs_you` must be at least
  30 degrees apart in hue, so "working" never reads as "needs you". A gold accent next to the amber
  `needs_you` fails this until `needs_you` moves.
- **Amber warning (`warn`, soft limits such as the usage meter at 80%):** `status.warn` must be in the
  amber/orange/yellow hue family (20-55 degrees), at least 15 degrees from `status.failed`, and must not
  read as the accent. Both `status.warn` and `status_text.warn` need at least 12 degrees of hue OR a
  1.5:1 luminance contrast against `palette.accent`, in both schemes; a saturation difference alone does
  not count (a bar crossing 80% must not just turn a more saturated gold).

`indigo.json` is the baseline. It repeats the built-in values exactly, and a test proves that
loading it changes nothing.

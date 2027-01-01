# Circuit — FlatCAM SVG icon set

Jose Vega (@jvegaf) contributed the original SVG theme and artwork in [PR #119](https://github.com/MariusAdrian88/FlatCAM_Evo/pull/119).

Project-owned, multi-color SVG icons for FlatCAM (S1, S6). Icons are rendered by
`appCommon.IconTheme.IconThemeResolver`, which substitutes palette tokens for the
active theme before rendering (Qt SVG does not resolve CSS custom properties).

## Naming and resolution

- One icon per file: `assets/icons/circuit/<name>.svg`.
- The canonical name is the logical icon name without size or extension
  (for example `save.svg`).
- Legacy raster requests such as `save32.png` are normalized to `save` and resolve
  to `assets/icons/circuit/save.svg` when it exists (S5 compatibility).
- If no SVG exists, the resolver falls back to the legacy raster resources
  (`assets/resources/` for light, `assets/resources/dark_resources/` for dark).

The raster files under `assets/resources/` stay as legacy fallback for mock apps and
names outside the SVG catalog; the SVG theme takes precedence whenever
`assets/icons/circuit/<name>.svg` exists (S5).

## Grid / geometry contract

Derived from the chosen workbench direction `design/icon-theme/02-outline-duotone.html`
(S3, S4):

- ViewBox: `0 0 24 24` (24x24 grid).
- Neutral outline stroke width: `1.2` (linecap/linejoin round where appropriate).
- Corner radius: `1.2` for small rounded rectangles (scale with the shape, keep the
  technical/CAD feel).
- Style: neutral outline + two-tone fill (duotone). Icons use more than one color.
- Keep clear silhouette and padding; avoid tiny details that collapse below 20 px.

## Token placeholder syntax

Use `var(--token)` placeholders in SVG attribute values. The resolver replaces
them with the active theme palette before rendering.

Available tokens (single source of truth in `appGUI/themes/*_style_sheet.py`):

| Token | Role |
| --- | --- |
| `ink` | Neutral outline / primary stroke. |
| `accent` | Primary accent (duotone fill/stroke). |
| `accent2` | Second accent (duotone fill pair). |
| `tint` | Soft tinted fill surface. |
| `paper` | Paper/light inner surface. |
| `surface` | App surface/background. |
| `muted` | Muted/disabled tone. |
| `border` | Border/separator tone. |
| `danger` | Semantic red variant (approved for the `apply_red` icon; not a stylesheet literal). |

Example:

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none">
  <rect x="3" y="3" width="18" height="18" rx="1.2"
        fill="var(--tint)" stroke="var(--ink)" stroke-width="1.2"/>
  <path d="M8 12h8" stroke="var(--accent)" stroke-width="1.2"
        stroke-linecap="round"/>
</svg>
```

## Adding an icon

1. Pick the canonical legacy name (without size/extension), e.g. `project_save`.
2. Create `assets/icons/circuit/<name>.svg` using the 24x24 grid and token placeholders.
3. Keep artwork original (S6); do not copy third-party icon SVGs.
4. Add/adjust the topical test when converting a call site (T2+).

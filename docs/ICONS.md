# LinKid icons — design guide

The LinKid PWA mark is a heartbeat line connecting two **hearts** — left =
**child / violet `#8F7BF0`**, right = **parent / orange `#FF8A3D`** — on the Ink
Slate ground. The pulse line itself is a left-to-right gradient
`#8F7BF0 → #2FD07A → #FF8A3D` (child → live → parent), echoing the status-strip
colours used throughout the app.

The mark sits on a vertical gradient background `#1C1630 → #100C1A`, optically
centred within a 70 % safe content area, the two heart terminals weighted to
read equally. The maskable variant scales the artwork into the 80 % safe zone
required by Android's adaptive-icon system.

## Where the files live

| Path | Purpose |
|---|---|
| `docs/icons/svg/icon.svg` | Master vector. Full-square background; source for the "any" PNGs + Apple touch icon. |
| `docs/icons/svg/icon-maskable.svg` | Same artwork scaled into the 80 % maskable safe zone. |
| `docs/icons/svg/icon-rounded.svg` | Squircle-clipped marketing variant (transparent corners). Display only — don't ship as a manifest icon. |
| `docs/icons/icon-1024.png` | Store / marketing master raster. |
| `docs/icons/icon-rounded-512.png` | Rendered preview of the rounded variant. |
| `docs/icons-preview.html` | Visual catalogue across sizes, grounds, and a home-screen mock. Open locally. |
| `server/static/icons/icon-192.png`, `icon-512.png` | Manifest `purpose: "any"` icons — full-square. |
| `server/static/icons/icon-maskable-192.png`, `icon-maskable-512.png` | Manifest `purpose: "maskable"` icons. |
| `server/static/icons/apple-touch-icon-180.png` | iOS Safari `<link rel="apple-touch-icon">`. |
| `server/static/icons/favicon-32.png`, `favicon-16.png` | Browser tab favicons. |

Anything served to the browser lives under `server/static/icons/`. Source
vectors, the marketing-only rounded variant, the 1024 master, and this design
guide live under `docs/icons/` and `docs/ICONS.md` so they're discoverable for
contributors without being exposed by the running server.

## Wiring

The mark is already wired into the PWA via:

- `server/templates/call.html` — `<link rel="icon">` (16 + 32), `<link rel="apple-touch-icon">` (180), and `<meta name="theme-color" content="#8F7BF0">`.
- `server/app/api.py` — the `/manifest.webmanifest` route advertises four
  icons (192/512 × any/maskable), `theme_color: "#8F7BF0"`, and
  `background_color: "#0F121A"`.
- `server/app/api.py` — the `/call` route version-stamps the favicons and the
  apple-touch icon alongside the JSX bundles so PWAs refresh the icon cache
  on every server restart (`ASSET_VERSION` bump).

If you regenerate the icons:

1. Drop the new PNGs into `server/static/icons/` (browser-facing set) and
   `docs/icons/` (sources + marketing).
2. Update the source SVGs in `docs/icons/svg/` so future regenerations stay
   reproducible.
3. Restart the server. `ASSET_VERSION` auto-bumps and every installed PWA
   reloads on next launch, picking up the new icons.

## Palette reference

The mark shares its palette with the rest of the app:

| Token | Hex | Role |
|---|---|---|
| `--accent` (violet) | `#8F7BF0` | Child / primary action. Left node, mark theme colour. |
| `--accent-press` | `#6E54E0` | Pressed-state violet. |
| (orange) | `#FF8A3D` | Parent / highlight. Right node, sender border on parent media. |
| `--green-tx` | `#2FD07A` | Live / online indicator. Centre of the pulse-line gradient. |
| `--bg` | `#0F121A` | Ink Slate ground. Manifest `background_color`. |
| Icon bg top | `#1C1630` | Icon-only background gradient stop. |
| Icon bg bottom | `#100C1A` | Icon-only background gradient stop. |

See `server/static/styles.css` (`:root`) for the full token set.

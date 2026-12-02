# Fjord Line (FJL) colour palette

The single source of truth for FJL colour in the WinAir-family screens — app
chrome, the native Latest Prices chart, and the Superset dashboard 10 charts.
Written 2026-12-02 for the "FJL joins the WinAir family" build
(`docs/fjl-winair-spec.md`, decisions D2 and D7).

**The rule (D2):** Fjord Line's logo red `#D7002B` is the brand, on WinAir's
light teal-grey filter card **verbatim**. Only the brand red and its pressed
step are FJL's own; every `FILTER_*` token is WinAir's value, copied, not
imported (`bannerTheme.ts` is live on production and must stay free to move on
its own). In charts, the competitor Color Line moves off red to blue so it can
never read as the host.

**How the numbers were measured.** Contrast is the WCAG 2.1 ratio from sRGB
relative luminance. Alpha tints are composited over the surface they render on
(straight alpha, as the browser does), and MUI's `lighten()` / `darken()` are
reproduced exactly, including their integer truncation. The categorical checks
in section 2 are `scripts/validate_palette.js` (OKLab ΔE ×100,
Machado–Oliveira–Fernandes CVD at severity 1.0), run against the surface the
series actually draws on. Do not change a hex without re-running both and
updating this file.

Surfaces used (from `context/ThemeContext.tsx`): light page `#F5F7FA`, light
paper `#FFFFFF`, dark page `#0F1419`, dark paper `#1A2332`; the chrome card
`#D9E5E6`; Superset's canvas `#FFFFFF` (the embed renders light only).

---

## 1. Brand core — `apps/web/src/components/dashboard/fjlTheme.ts`

| Role | Hex | Notes |
|---|---|---|
| Brand red `BANNER_BG` | `#D7002B` | Fjord Line logo red; the anchor for everything below |
| Pressed `BANNER_HEADER_BG` | `#AC0022` | exactly `darken(#D7002B, 0.2)`, so the chips' computed hover and the Apply hover are the same step |
| Brand ink, dark mode `brandInk` | `lighten(#D7002B, 0.3)` = `#E34C6A` | flat red is too thin on dark paper (see below) |
| `SCOPE_ACCENT` / `SCOPE_ACCENT_PRESSED` / `scopeInk` | aliases of the three above | FJL keeps "where you are" chrome on brand, like WinAir — only Liat splits it |

Red is an **accent**, not a surface. It fills the committing action (Apply),
the selected section pill, the Cap date and Currency chips and the app-bar
avatar; everything else in the cards is the teal-grey vocabulary below.

### Measured contrast — brand

| Pair | Ratio | Requirement | |
|---|---|---|---|
| White text on `#D7002B` (Apply, selected tab pill, Cap date / Currency chips, avatar) | **5.35:1** | 4.5 | pass |
| White text on `#AC0022` (hover / pressed) | **7.56:1** | 4.5 | pass |
| `#D7002B` on white (host operator's legend text, outlined "Latest data" chip, tooltip names) | **5.35:1** | 4.5 | pass |
| `#D7002B` on the light page `#F5F7FA` (header chip row) | **4.99:1** | 4.5 | pass |
| `#D7002B` fill against the card `#D9E5E6` (Apply button edge — non-text) | **4.15:1** | 3.0 | pass |
| Dark mode: `#E34C6A` on the dark page `#0F1419` (spinners, chart controls) | **4.86:1** | 4.5 | pass |
| Dark mode: `#E34C6A` on dark paper `#1A2332` | **4.14:1** | 3.0 (icons, sliders) | pass for non-text; 0.36 short of 4.5 for body text |
| Dark mode: flat `#D7002B` on dark paper — why brandInk lightens | 2.95:1 | — | not used |

For comparison, WinAir's `#CD1F25` measures 5.50 / 7.64 / 5.50 / 5.12 / 4.27
/ 5.27 / 4.50 on the first seven pairs. Fjord Line's red has slightly higher
relative luminance (0.146 against 0.141) and its dark-mode ink slightly lower,
so every FJL figure sits 0.1–0.4 below WinAir's.

### Known shortfall — sidebar selected rows

The sidebar paints its selected row as `SCOPE_ACCENT` text on a tint of the
same colour (`components/layout/sidebarSubItem.ts`, alphas tuned for WinAir's
red). With FJL's red:

| Pair | FJL | WinAir | Requirement |
|---|---|---|---|
| Selected row: `#D7002B` on its 10% tint over white | **4.47:1** | 4.68 | 4.5 (13px bold) — **0.03 short** |
| Selected row hover: on its 12% tint | **4.31:1** | 4.52 | 4.5 — 0.19 short |
| Dark: `#E34C6A` on its 28% tint over `#1A2332` | **3.64:1** | 3.80 | 4.5 — short, as WinAir already is |
| Dark hover: on its 36% tint | **3.37:1** | 3.52 | 4.5 — short, as WinAir already is |

Not fixable inside FJL's own theme without breaking the spec: the brand hex is
fixed (D2) and `SCOPE_*` must alias it. The clean fix is in the shared sidebar
(a per-tenant tint alpha, or a darker selected-row ink such as the pressed
`#AC0022`, which reads 6.32:1 on the brand's 10% tint and 6.09:1 on the 12%
hover tint), and it should be decided for the whole red family at once —
WinAir's dark-mode rows are already below 4.5.

---

## 2. Operator identity — charts

Used wherever a series is a ferry **operator**: the native Latest Prices chart
(`components/dashboard/tenantCarrierColors.ts`, table `fjl`) and dashboard
10's `label_colors` (`scripts/superset/fjl_dash10_provision.py`, superset
build). The two are one assignment in two mirrors — change both or neither.

| Operator | Hex | Role | On white | On dark page |
|---|---|---|---|---|
| **Fjord Line** | `#D7002B` | host (`role = reference`) | 5.35:1 | 3.46:1 |
| Color Line | `#2A78D6` | competitor — blue, not its own red | 4.42:1 | 4.19:1 |
| Go Nordic | `#1BAF7A` | competitor | 2.82:1 ⚠ | 6.58:1 |
| DFDS | `#C08A00` | competitor | 3.05:1 | 6.06:1 |

These are WinAir's Palette A hexes for the same slots (host red, `#2A78D6`,
`#1BAF7A`, `#C08A00`), so the family reads as one product.

Validator, legend order (host first, competitors alphabetical — the order the
Latest Prices legend uses): `#D7002B,#2A78D6,#C08A00,#1BAF7A`

| Run | Lightness | Chroma | CVD (worst) | Normal vision (worst) | Contrast |
|---|---|---|---|---|---|
| light, surface `#FFFFFF`, adjacent | PASS | PASS | PASS — ΔE 10.2 (protan, `#1BAF7A`↔`#C08A00`) | PASS — ΔE 18.2 | WARN `#1BAF7A` 2.82:1 |
| light, surface `#FFFFFF`, all pairs | PASS | PASS | PASS — ΔE 10.2 | PASS — ΔE 18.2 | WARN `#1BAF7A` 2.82:1 |
| dark, surface `#0F1419`, adjacent | PASS | PASS | PASS — ΔE 10.2 | PASS — ΔE 18.2 | PASS |

Go Nordic's 2.82:1 on white is WinAir's `5L` slot and carries the same relief:
it is always named in the legend and in every tooltip and pinned card, never
identified by colour alone. On dev data (through 2026-05-22) Go Nordic has
priced fares on only two Monday wide files (2026-05-04 and 2026-05-18, the
cruises Copenhagen → Copenhagen and Oslo → Oslo), and DFDS appears on Monday
files with no priced fare at all — so the daily routes plot Fjord Line against
Color Line, and the other two slots are reserved for when they price.

**Fallbacks** colour only an operator the view could not name (it then emits
the website domain, which sorts after the named operators): violet `#7C3AED`
first — validated in that position, all checks PASS — then slate `#64748B`, a
deliberately grey-reading neutral (below the chroma floor by design, as in the
Liat and JY tables). No red-family fallback: nothing may impersonate Fjord Line.

---

## 3. Chrome card — WinAir's, verbatim

Every value is `bannerTheme.ts`'s, copied into `fjlTheme.ts`.

| Token | Value | Measured |
|---|---|---|
| `FILTER_BG` (surface) | `#D9E5E6` | — |
| `FILTER_INK` | `#1E3438` | 10.17:1 on the surface |
| `FILTER_LABEL_INK` | `#40585C` | 5.89:1 on the surface |
| `FILTER_MUTED_INK` | `#5C7478` | 3.86:1 on the surface, 4.97:1 on the white fields it is used inside |
| `FILTER_ACCENT` (chosen state, sliders, chips) | `#2F6E73` | 4.53:1 on the surface, 5.84:1 on white; white on it 5.84:1 |
| `FILTER_ERROR_INK` / `FILTER_ERROR_BG` | `#9A2A22` / `rgba(154,42,34,0.09)` | 5.97:1 on the surface, 5.19:1 on its own tint |
| `FILTER_CHIP_BG` | `rgba(47,110,115,0.14)` | — |
| `FILTER_FIELD_BG` / `FILTER_FIELD_LINE` | `#ffffff` / `rgba(30,52,56,0.45)` | field edge 2.56:1 against white |
| `FILTER_BORDER` | `rgba(30,52,56,0.13)` | — |
| `FILTER_DISABLED_BG` / `FILTER_DISABLED_INK` | `rgba(30,52,56,0.10)` / `rgba(30,52,56,0.38)` | disabled — exempt |
| `FILTER_HOVER_BG` | `rgba(30,52,56,0.07)` | — |
| `FILTER_SKELETON` / `FILTER_SKELETON_TEXT` | `rgba(30,52,56,0.11)` / `rgba(30,52,56,0.08)` | — |
| `FILTER_SLIDER_RAIL` | `rgba(30,52,56,0.28)` | — |
| `FILTER_SKELETON_COUNT` | `3` | FJL's visible filters: Route (O&D), Days Left, Trip Type (no Flight Number / Stops — D3) |

`#2F6E73` is a UI accent only and never a series colour. Red is kept off the
chosen state for the same reason as on WinAir: on this surface it would read as
an error, and it is reserved for Apply.

---

## 4. Data-table page (`pages/cfl/CflCpiPage.tsx`, D7)

Brand colours only, through `useTenantChrome()` — the same treatment as the
airline grids: the Pricing tab's indicator and selected label, the Export and
Reset buttons and the loading spinner wear `brandInk`; the expanded row's left
rule wears `brandInk`; the empty state's boat mark wears `brandInk` (there is
no action button on this page for an accent to land on). The platform admin
(multi-module session) gets no chrome and keeps theme primary.

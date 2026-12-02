/**
 * Palette for the Fjord Line (FJL) dashboard chrome — a sibling of
 * bannerTheme.ts (WinAir).
 *
 * The owner asked for FJL to look and work like WinAir (spec decision D2):
 * Fjord Line's logo red as the brand, on WinAir's light teal-grey filter card
 * VERBATIM. So every FILTER_* token below is WinAir's value copied as-is, and
 * only the brand red and its pressed step differ. bannerTheme.ts is
 * deliberately NOT imported or edited: WinAir is live on production, and the
 * two tenants must be free to move apart later.
 *
 * Contrast, measured (WCAG 2.1 relative luminance; full table and method in
 * docs/fjl-palette.md): white on BANNER_BG 5.35:1, white on BANNER_HEADER_BG
 * 7.56:1, BANNER_BG on white 5.35:1, BANNER_BG against the teal-grey surface
 * 4.15:1 (a filled button there, so the 3:1 non-text floor applies), dark-mode
 * brandInk #E34C6A on the dark page 4.86:1. Do not change a hex here without
 * re-measuring and updating that document.
 */

import { lighten } from '@mui/material/styles';
import type { Theme } from '@mui/material/styles';

/** Fjord Line brand red, from the Fjord Line logo. */
export const BANNER_BG = '#D7002B';

/**
 * Mode-aware brand ink for chrome OUTSIDE the fixed surfaces (sidebar rows,
 * spinners, chart controls): flat red on light surfaces, lightened on dark
 * paper where flat #D7002B is too thin. Same contract as WinAir's brandInk.
 */
export const brandInk = (theme: Theme) =>
  theme.palette.mode === 'dark' ? lighten(BANNER_BG, 0.3) : BANNER_BG;
/** The pressed state of red chrome — one step darker than brand. */
export const BANNER_HEADER_BG = '#AC0022';

/**
 * The colour of "where you are" chrome — the selected section pill in the tab
 * row and the Latest data / Cap date / Currency chips. FJL keeps it on brand,
 * like WinAir; only Liat splits scope from brand. Aliases, not new hexes.
 */
export const SCOPE_ACCENT = BANNER_BG;
/** Its hover/pressed step. */
export const SCOPE_ACCENT_PRESSED = BANNER_HEADER_BG;
/** Mode-aware ink form of SCOPE_ACCENT — for FJL simply brandInk. */
export const scopeInk = brandInk;

// ── The LIGHT dashboard chrome — WinAir's, verbatim ────────────
// Copied value-for-value from bannerTheme.ts (decision D2). If WinAir's card
// ever changes, FJL does not follow automatically; that is on purpose.

/** The surface both cards sit on. */
export const FILTER_BG = '#D9E5E6';
/** Card edge — the surface alone is too close to a white page to bound it. */
export const FILTER_BORDER = 'rgba(30,52,56,0.13)';
/** Primary text: the "Filters" title, selected values, active labels. */
export const FILTER_INK = '#1E3438';
/** Field labels and other supporting text. */
export const FILTER_LABEL_INK = '#40585C';
/** Icons, placeholders, and idle readouts. */
export const FILTER_MUTED_INK = '#5C7478';
/**
 * Teal accent for anything chosen — the selected-value chips, active field
 * borders, the "+N" pill, the active-count chip, the range sliders. Red stays
 * reserved for Apply, the one committing action in the card.
 */
export const FILTER_ACCENT = '#2F6E73';
/** Selected-value chips inside a field. */
export const FILTER_CHIP_BG = 'rgba(47,110,115,0.14)';
/** Fill for fields and idle tab pills. */
export const FILTER_FIELD_BG = '#ffffff';
export const FILTER_FIELD_LINE = 'rgba(30,52,56,0.45)';
/** Disabled Apply / Clear, and the hover wash behind Clear. */
export const FILTER_DISABLED_BG = 'rgba(30,52,56,0.10)';
export const FILTER_DISABLED_INK = 'rgba(30,52,56,0.38)';
export const FILTER_HOVER_BG = 'rgba(30,52,56,0.07)';
/** Loading skeletons — the field block and the label line above it. */
export const FILTER_SKELETON = 'rgba(30,52,56,0.11)';
export const FILTER_SKELETON_TEXT = 'rgba(30,52,56,0.08)';
/** "Filters unavailable", and the tab row's degraded-nav warning. Deep red,
 *  which is NOT the brand red — error must never read as Fjord Line. */
export const FILTER_ERROR_INK = '#9A2A22';
export const FILTER_ERROR_BG = 'rgba(154,42,34,0.09)';
/** Unfilled part of a range slider. */
export const FILTER_SLIDER_RAIL = 'rgba(30,52,56,0.28)';

/** Loading-skeleton field count for the top filter bar: FJL's visible filters
 *  after suppression — Route (O&D), Days Left, Trip Type. Dashboard 10 has no
 *  Flight Number or Stops filter (decision D3). */
export const FILTER_SKELETON_COUNT: number = 3;

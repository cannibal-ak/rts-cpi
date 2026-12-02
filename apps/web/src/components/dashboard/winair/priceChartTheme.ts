/**
 * Series colours for the WinAir Latest Prices chart.
 *
 * These are the same hexes the WinAir Superset charts use (see
 * scripts/superset_provision_winair.py), so the native chart and the
 * embedded dashboard above it agree on what colour each airline is. An
 * airline that changed colour between the two panes would read as two
 * different carriers.
 *
 * WM is the WinAir brand red (bannerTheme BANNER_BG): on this dashboard it
 * is always the host carrier, and the whole point of the chart is comparing
 * everyone else against it. The competitor hues are spaced for colourblind
 * safety around that fixed anchor — the set passes the palette validator in
 * light AND dark mode (worst adjacent CVD ΔE 12.9, normal-vision floor 23),
 * with legend order host-first-then-alphabetical as the adjacency chain.
 * BW is gold, not amber: the sold-out availability markers wear
 * theme warning amber, and the two must not impersonate each other.
 */

/** Airlines with a colour fixed by the Superset provisioning script. */
const KNOWN_AIRLINE_COLORS: Record<string, string> = {
  WM: '#CD1F25',
  '5L': '#1BAF7A',
  '7Z': '#8B5CF6',
  BW: '#C08A00',
  DM: '#0891B2',
  Exp: '#A05A2C',
  Expedia: '#A05A2C',
  JY: '#2A78D6',
  S6: '#D6208F',
};

/**
 * Fallbacks for carriers nobody has named yet (7Z and DM graduated to fixed
 * colours above). Assigned by first appearance rather than hashing the code,
 * so a route's legend reads in a stable order and two carriers can never
 * collide on the same colour within one chart. No red-family entries — a
 * fallback must never impersonate the host carrier.
 */
const FALLBACK_COLORS = [
  '#64748B',
  '#0070C0',
  '#0F766E',
  '#B45309',
  '#7C3AED',
];

/**
 * A tenant's carrier-identity colours: the fixed per-code map plus the
 * fallback cycle for carriers nobody has named yet. WinAir's table below is
 * the default everywhere; other tenants register theirs in
 * ../tenantCarrierColors.ts (which is also where the shape is documented).
 */
export interface CarrierColorTable {
  known: Record<string, string>;
  fallbacks: string[];
}

/** WinAir's table — the historical constants above, bundled. */
export const WINAIR_CARRIER_TABLE: CarrierColorTable = {
  known: KNOWN_AIRLINE_COLORS,
  fallbacks: FALLBACK_COLORS,
};

/**
 * Build a code → colour map for exactly the airlines present.
 *
 * `airlines` should already be in the order you want the legend to read;
 * fallbacks are handed out in that order. `table` selects the tenant's
 * identity colours and defaults to WinAir's, so pre-existing call sites are
 * unchanged; branded tenants pass useCarrierColorTable()'s result.
 */
export function buildAirlineColorMap(
  airlines: string[],
  table: CarrierColorTable = WINAIR_CARRIER_TABLE,
): Record<string, string> {
  const map: Record<string, string> = {};
  let nextFallback = 0;
  for (const code of airlines) {
    const known = table.known[code];
    if (known) {
      map[code] = known;
    } else {
      map[code] = table.fallbacks[nextFallback % table.fallbacks.length];
      nextFallback += 1;
    }
  }
  return map;
}

/**
 * Line style + marker per ROUTE, when more than one is plotted.
 *
 * Colour already means airline and must keep meaning only that — the chart
 * sits beside Superset charts that colour the same carriers the same way. So
 * route needs a second, orthogonal channel: dash pattern for the line, shape
 * for the marker. Both are readable in monochrome and to colour-blind
 * viewers, which colour alone is not.
 *
 * Five entries. Beyond that the styles repeat and the chart says so rather
 * than silently drawing two routes identically.
 */
export const ROUTE_STYLES: Array<{ dash: 'solid' | 'dashed' | 'dotted' | number[]; symbol: string }> = [
  { dash: 'solid', symbol: 'circle' },
  { dash: 'dashed', symbol: 'triangle' },
  { dash: 'dotted', symbol: 'diamond' },
  { dash: [7, 3, 2, 3], symbol: 'roundRect' },
  { dash: [11, 4], symbol: 'arrow' },
];

/** How many distinct route styles exist before they start repeating. */
export const ROUTE_STYLE_COUNT = ROUTE_STYLES.length;

/**
 * Marker heights for the two no-fare classes, on a hidden 0–1 axis.
 *
 * A no-fare marker states "this day had nothing to buy" — it is not a price,
 * so it cannot sit on the fare axis, where zooming would move it and its
 * height would read as a value. The chart gives the markers their own
 * invisible 0–1 axis pinned to the plot floor; these are their positions on
 * it. Two distinct heights, sold-out above not-on-sale, so a date carrying
 * both classes shows two markers instead of one hiding the other.
 */
export const SOLD_OUT_Y = 0.06;
export const NOT_ON_SALE_Y = 0.025;

/**
 * Legend and tooltip names for the availability markers. 'sold_out' is a day
 * where fares were observed but every one was zero — the seats are gone.
 * 'not_on_sale' is a day the feed carried no bookable inventory at all yet.
 */
export const AVAILABILITY_LABELS: Record<'sold_out' | 'not_on_sale', string> = {
  sold_out: 'Sold out',
  not_on_sale: 'Not on sale',
};

/**
 * Upper bound of the dashboard's "Days Left" filter.
 *
 * That filter targets `days_left` on the velocity dataset, which only ever
 * reaches 45. The pricing side measures days-before-departure independently
 * (`dep_date - cap_date`) and reaches 85, with about a third of WinAir's rows
 * beyond 45. The two are different columns from different datasets that merely
 * share a unit — so applying the filter here has a ceiling the user has to be
 * told about, rather than silently dropping a third of the fares.
 *
 * Airline dashboards only. FJL's Days Left filter targets days_left on its
 * own fares dataset — the same travel_date − cap_date the ferry price points
 * carry as dbd — so it has no ceiling to warn about.
 */
export const DAYS_LEFT_MAX = 45;

/**
 * Outer width of a pinned fare card, its 5px of borders included. Shared
 * because the chart lays the cards out over the plot and keeps them inside
 * it, which needs the width up front.
 */
export const PRICE_CARD_WIDTH = 224;

/** Two-letter day label used in the card's "Departing" line, e.g. "Th". */
const DAY_LABELS = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];

/**
 * "30-07-2026 (Th) 07:50" — the departure line on a price card.
 *
 * `time` is a feed clock string and may be absent or in either of the two
 * shapes the feeds use, so it is normalised rather than trusted. The date
 * is parsed as UTC: dep_date is a calendar date with no zone, and letting
 * the browser's local offset shift it would move a late-evening departure
 * onto the wrong day.
 */
export function formatDeparture(depDate: string, time: string | null): string {
  const parsed = new Date(`${depDate}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime())) return depDate;
  const dd = String(parsed.getUTCDate()).padStart(2, '0');
  const mm = String(parsed.getUTCMonth() + 1).padStart(2, '0');
  const yyyy = parsed.getUTCFullYear();
  const day = DAY_LABELS[parsed.getUTCDay()];
  const clock = formatClock(time);
  return `${dd}-${mm}-${yyyy} (${day})${clock ? ` ${clock}` : ''}`;
}

/**
 * Normalise a feed clock string to "HH:MM".
 *
 * WinAir sends "HH:MM", JY and PW send "HHMM". Anything that is not four
 * digits after stripping the colon is returned as-is rather than reshaped
 * into something that looks authoritative but isn't.
 */
export function formatClock(value: string | null): string {
  if (!value) return '';
  const raw = value.trim().replace(':', '');
  if (raw.length !== 4 || !/^\d{4}$/.test(raw)) return value.trim();
  return `${raw.slice(0, 2)}:${raw.slice(2)}`;
}

/** "00:45" from 45 minutes. */
export function formatDuration(minutes: number | null): string {
  if (minutes === null || minutes < 0) return '';
  const hours = Math.floor(minutes / 60);
  const mins = minutes % 60;
  return `${String(hours).padStart(2, '0')}:${String(mins).padStart(2, '0')}`;
}

/** Minutes past midnight from a feed clock string, or null. Mirrors the API's parser. */
export function clockToMinutes(value: string | null): number | null {
  if (!value) return null;
  const raw = value.trim().replace(':', '');
  if (raw.length !== 4 || !/^\d{4}$/.test(raw)) return null;
  const hours = Number(raw.slice(0, 2));
  const mins = Number(raw.slice(2));
  if (hours > 23 || mins > 59) return null;
  return hours * 60 + mins;
}

/** Departure-time slider bounds, in minutes past midnight. A full day. */
export const DEP_TIME_MIN = 0;
export const DEP_TIME_MAX = 1439;

/**
 * Duration slider bounds, in minutes.
 *
 * Capped at 24h because that is genuinely the ceiling of what the data can
 * express, not a UI choice: arrival is stored as a clock time with no date, so
 * a journey crossing midnight is read as wrapping into the same day. Measured
 * on WinAir's live data, the longest derivable duration is exactly 23:59 —
 * the wrap ceiling. Offering a 36-hour range would imply we can tell a 30-hour
 * itinerary from a 6-hour one; we cannot.
 *
 * Airline data only — ferry sailings (FJL) have a real ceiling well past
 * 24h; see FERRY_DURATION_MAX.
 */
export const DURATION_MIN = 0;
export const DURATION_MAX = 1440;

/**
 * Duration slider ceiling for ferry sailings (FJL), in minutes: 48h.
 *
 * Unlike the airline feeds, the ferry view stores duration_min itself, with
 * the midnight rollover already corrected, so a long sailing is a measured
 * fact rather than a wrap-around guess. Measured on FJL's dev data: crossings
 * 145–325 min, overnight sailings 660–1080, cruises up to 2820 (47h) — so the
 * airline 24h ceiling would hide every cruise. 48h is the next whole day.
 */
export const FERRY_DURATION_MAX = 2880;

/**
 * Arrival clock with a day marker for ferry sailings, e.g. "09:30 (+1)".
 *
 * Overnight crossings and cruises arrive on a later day, which arr_time alone
 * cannot say. The ferry view's duration_min is rollover-corrected, so
 * departure + duration does — but only when it agrees with the arrival clock;
 * if the two disagree the bare clock is returned rather than a day marker the
 * data does not support.
 */
export function formatArrival(
  depTime: string | null, durationMin: number | null, arrTime: string | null,
): string {
  const clock = formatClock(arrTime);
  const dep = clockToMinutes(depTime);
  const arr = clockToMinutes(arrTime);
  if (!clock || dep === null || arr === null || durationMin === null || durationMin < 0) return clock;
  if ((dep + durationMin) % 1440 !== arr) return clock;
  const days = Math.floor((dep + durationMin) / 1440);
  return days > 0 ? `${clock} (+${days})` : clock;
}

/** "6 days ago" / "today" / "yesterday", from a capture date. */
export function formatSeen(capDate: string): string {
  const captured = new Date(`${capDate}T00:00:00Z`);
  if (Number.isNaN(captured.getTime())) return capDate;
  const today = new Date();
  const todayUtc = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate());
  const days = Math.round((todayUtc - captured.getTime()) / 86_400_000);
  if (days <= 0) return 'today';
  if (days === 1) return 'yesterday';
  return `${days} days ago`;
}

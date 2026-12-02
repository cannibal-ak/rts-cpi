import { useEffect, useState, type PointerEvent } from 'react';
import {
  Box, Typography, IconButton, Collapse, Tooltip, CircularProgress,
} from '@mui/material';
import {
  Close, ExpandLess, ExpandMore, ShowChart, FlightTakeoff, DirectionsBoat, DragIndicator,
} from '@mui/icons-material';
import { api } from '../../../api';
import type {
  CflPricePoint, PricePoint, PriceHistoryPoint, PriceHistoryResponse,
} from '../../../api/client';
import {
  formatArrival, formatClock, formatDeparture, formatDuration, formatSeen, PRICE_CARD_WIDTH,
} from './priceChartTheme';
import { useBrandedChrome } from '../tenantChrome';

/** See LatestPricesPanel: the cfl endpoints serve one tenant, named explicitly. */
const CFL_TENANT = 'FJL';

/** Trip types as a ferry passenger would say them. */
const FERRY_TRIP_LABELS: Record<string, string> = { OW: 'One way', RT: 'Return', CRUISE: 'Cruise' };

/** A fare-split field as a number, or null. Tolerates decimal strings — a
 *  Pydantic Decimal serialises as one — so a schema choice upstream cannot
 *  blank the split. */
function toAmount(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Pointer handlers the header wears when the card can be dragged by it. */
export interface DragHandleProps {
  onPointerDown: (e: PointerEvent<HTMLElement>) => void;
  onPointerMove: (e: PointerEvent<HTMLElement>) => void;
  onPointerUp: (e: PointerEvent<HTMLElement>) => void;
  onPointerCancel: (e: PointerEvent<HTMLElement>) => void;
}

interface PriceDetailCardProps {
  point: PricePoint;
  /** Series colour, so a card is visually tied to the dot it came from. */
  color: string;
  currency: string | null;
  /** Name the market when more than one route is plotted. */
  showMarket?: boolean;
  onClose: () => void;
  /** Makes the header a drag handle. The parent owns where the card sits. */
  dragHandle?: DragHandleProps;
  /**
   * Set only for a cruise/ferry tenant (FJL): the point came from the cfl
   * endpoint in this currency, so the card speaks ferry (operator, ship,
   * crossing time, fare split) and reads its history from the cfl endpoint.
   * Omitted, the card is the airline card, unchanged.
   */
  ferryCurrency?: string;
}

/** One label/value line. Values that are absent render an em-dash, never a zero. */
function DetailRow({ label, value, tint }: { label: string; value: string; tint?: boolean }) {
  return (
    <Box
      sx={{
        display: 'flex',
        justifyContent: 'space-between',
        alignItems: 'baseline',
        gap: 1,
        px: 1,
        py: 0.15,
        // Alternating tint, as in the reference card — it keeps a long
        // label/value list scannable without drawing rules between rows.
        bgcolor: tint ? 'action.hover' : 'transparent',
      }}
    >
      <Typography sx={{ fontSize: 10.5, lineHeight: 1.4, color: 'text.secondary', whiteSpace: 'nowrap' }}>
        {label}
      </Typography>
      <Typography
        sx={{
          fontSize: 10.5,
          lineHeight: 1.4,
          fontWeight: 500,
          color: 'text.primary',
          textAlign: 'right',
          fontVariantNumeric: 'tabular-nums',
          wordBreak: 'break-word',
        }}
      >
        {value || '—'}
      </Typography>
    </Box>
  );
}

/** Money, to 2dp, grouped. The currency lives in the section header, not per row. */
function money(value: number): string {
  return value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/**
 * Fare history as a bare inline SVG rather than a second charting instance.
 *
 * One ECharts instance per open card would be several instances competing
 * for canvases and resize observers to draw a dozen points. A polyline is
 * enough for a trend read; the numbers beneath it carry the precision.
 */
function Sparkline({ points, color, noun = 'flight' }: {
  points: PriceHistoryPoint[];
  color: string;
  /** What one priced departure is called: 'flight', or 'sailing' for a ferry. */
  noun?: string;
}) {
  if (points.length < 2) {
    return (
      <Typography sx={{ fontSize: 11, color: 'text.secondary', px: 1, py: 0.5 }}>
        {points.length === 1
          ? `Only one capture holds this ${noun} — no trend to draw yet.`
          : `No earlier captures hold this ${noun}.`}
      </Typography>
    );
  }

  // Roughly the card's inner width, so the dots stay round when stretched.
  const width = 200;
  const height = 36;
  const fares = points.map(p => p.tot_fare);
  const min = Math.min(...fares);
  const max = Math.max(...fares);
  // A flat series would divide by zero; pin it to the middle of the band.
  const span = max - min || 1;
  const coords = points.map((p, i) => {
    const x = (i / (points.length - 1)) * (width - 4) + 2;
    const y = height - 4 - ((p.tot_fare - min) / span) * (height - 8);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });

  const first = points[0];
  const last = points[points.length - 1];
  const delta = last.tot_fare - first.tot_fare;

  return (
    <Box sx={{ px: 1, pt: 0.5, pb: 0.75 }}>
      <svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
        <polyline
          points={coords.join(' ')}
          fill="none"
          stroke={color}
          strokeWidth={1.5}
          strokeLinejoin="round"
          strokeLinecap="round"
        />
        {coords.map((c, i) => {
          const [cx, cy] = c.split(',');
          return <circle key={i} cx={cx} cy={cy} r={2} fill={color} />;
        })}
      </svg>
      <Typography sx={{ fontSize: 10.5, color: 'text.secondary', fontVariantNumeric: 'tabular-nums' }}>
        {money(first.tot_fare)} → {money(last.tot_fare)}
        {delta !== 0 && (
          <Box
            component="span"
            sx={{ ml: 0.5, color: delta > 0 ? 'error.main' : 'success.main', fontWeight: 600 }}
          >
            ({delta > 0 ? '+' : ''}{money(delta)})
          </Box>
        )}
        <Box component="span" sx={{ ml: 0.5 }}>
          across {points.length} captures
        </Box>
      </Typography>
    </Box>
  );
}

/**
 * The ferry card's detail rows — the counterpart of the airline rows, in a
 * ferry passenger's words. No flight number and no stops: a sailing has
 * neither.
 */
function FerryRows({ point }: { point: CflPricePoint }) {
  const ship = point.ship ?? point.equip_code ?? '';
  const product = point.product ?? point.ff_code ?? '';
  // 'none' is the feed's word for "no cabin in this fare" (seat / deck fares).
  const cabin = point.cabin_desc || point.cab_name
    || (point.cab_code && point.cab_code !== 'none' ? point.cab_code : '');
  const trip = point.trip_type ? FERRY_TRIP_LABELS[point.trip_type] ?? point.trip_type : '';
  return (
    <>
      <DetailRow label="Departure" value={formatDeparture(point.dep_date, point.dep_time)} tint />
      {/* "+1" when an overnight sailing arrives the next day. */}
      <DetailRow label="Arrival" value={formatArrival(point.dep_time, point.duration_min, point.arr_time)} />
      <DetailRow label="Crossing time" value={formatDuration(point.duration_min)} tint />
      <DetailRow label="Ship" value={ship} />
      <DetailRow label="Product" value={product} tint />
      <DetailRow label="Cabin" value={cabin} />
      <DetailRow label="Trip" value={trip} tint />
      {point.veh_size && <DetailRow label="Vehicle size" value={point.veh_size} />}
      {point.num_pax != null && (
        <DetailRow label="Passengers" value={String(point.num_pax)} tint={!!point.veh_size} />
      )}
    </>
  );
}

/**
 * The ferry price split — Passenger · Vehicle · Cabin parts of the total, as
 * the operator publishes them. Some fares (cruise packages) publish only the
 * total, with every part zero; saying so beats three rows of 0.00 that do not
 * add up to it.
 *
 * pax_fare is the price PER PASSENGER, not the passengers' share of the
 * total: on dev, every priced row with num_pax = 2 (Fjord Line's overnight
 * crossings, Color Line's cruises) reconciles as 2 × pax + vehicle + cabin =
 * total and none as pax + vehicle + cabin. So a multi-passenger fare shows
 * its count, "2 × 350.00", and the rows visibly add up. Where even that does
 * not reconcile (Go Nordic's cruises publish a cabin part only), the card
 * says so instead of implying the parts are the whole fare.
 */
function FerrySplit({ point }: { point: CflPricePoint }) {
  const pax = toAmount(point.pax_fare);
  const veh = toAmount(point.veh_fare);
  const cab = toAmount(point.cab_fare);
  if (![pax, veh, cab].some(v => v !== null && v !== 0)) {
    return (
      <Typography sx={{ fontSize: 10.5, color: 'text.secondary', px: 1, py: 0.15 }}>
        No passenger / vehicle / cabin split published for this fare.
      </Typography>
    );
  }
  const paxCount = point.num_pax != null && point.num_pax > 1 ? point.num_pax : 1;
  const parts = paxCount * (pax ?? 0) + (veh ?? 0) + (cab ?? 0);
  // Taxes are 0 throughout this feed; either reading of them reconciles.
  const reconciles = [point.tot_fare, point.tot_fare - point.tax]
    .some(total => Math.abs(parts - total) < 0.005);
  return (
    <>
      <DetailRow
        label={paxCount > 1 ? 'Passengers' : 'Passenger'}
        value={pax === null ? '' : paxCount > 1 ? `${paxCount} × ${money(pax)}` : money(pax)}
      />
      <DetailRow label="Vehicle" value={veh === null ? '' : money(veh)} tint />
      <DetailRow label="Cabin" value={cab === null ? '' : money(cab)} />
      {point.tax > 0 && <DetailRow label="Tax" value={money(point.tax)} tint />}
      {!reconciles && (
        <Typography sx={{ fontSize: 10, color: 'text.secondary', px: 1, py: 0.15 }}>
          The published parts do not add up to the total for this fare.
        </Typography>
      )}
    </>
  );
}

/**
 * The full detail behind one plotted fare.
 *
 * Cards are pinned by clicking a point and stay open until dismissed, so
 * several can sit side by side for comparison — which is the reason this is
 * a card and not a tooltip. Everything shown comes from the point itself;
 * only the fare history is fetched, and only when asked for.
 */
export default function PriceDetailCard({
  point, color, currency, showMarket, onClose, dragHandle, ferryCurrency,
}: PriceDetailCardProps) {
  const { brandInk } = useBrandedChrome();
  const isFerry = ferryCurrency !== undefined;

  const [expanded, setExpanded] = useState(true);
  const [showHistory, setShowHistory] = useState(false);
  const [history, setHistory] = useState<PriceHistoryPoint[] | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);

  // Ferry only: the in-flight flag is neither a guard nor a trigger here. As
  // one, it re-ran this effect the moment the effect itself set it true, and
  // that re-run's cleanup cancelled the request just started — the history
  // never landed and the spinner stayed up for good (reproduced against
  // react-dom 18). The airline path keeps its original guard and trigger set
  // untouched, so WM/DA/5L/JY/PW behave exactly as before; that same
  // pre-existing defect on their side is reported for the owner to approve
  // rather than changed under invariant 2.
  const loadingTrigger = isFerry ? false : historyLoading;

  useEffect(() => {
    if (!showHistory || history !== null || (!isFerry && historyLoading)) return;
    let cancelled = false;
    setHistoryLoading(true);
    setHistoryError(null);
    // A ferry sailing has no flight number: it is route + operator + date +
    // departure time, inside ONE currency — the row's own, which is the
    // selected one (a currency change refetches and closes every card).
    const request: Promise<PriceHistoryResponse> = isFerry
      ? api.cfl.getCflPriceHistory({
        tenant: CFL_TENANT,
        origin: point.origin,
        destination: point.destination,
        airline: point.airline,
        dep_date: point.dep_date,
        ...(point.dep_time ? { dep_time: formatClock(point.dep_time) } : {}),
        ...(point.trip_type ? { trip_type: point.trip_type } : {}),
        currency: point.curr ?? ferryCurrency,
      })
      : api.airline
      .getPriceHistory({
        origin: point.origin,
        destination: point.destination,
        airline: point.airline,
        dep_date: point.dep_date,
        ...(point.flt_num ? { flt_num: point.flt_num } : {}),
        // Scope to the pinned point's itinerary type: on a tenant with both
        // OW and RT rows (5L) the same flight/date carries two fare lines.
        ...(point.trip_type ? { trip_type: point.trip_type } : {}),
      });
    request
      .then(res => { if (!cancelled) setHistory(res.points); })
      .catch(err => {
        if (cancelled) return;
        console.error('[LatestPrices] price history failed:', err);
        setHistoryError(err?.message ?? 'could not load history');
      })
      .finally(() => { if (!cancelled) setHistoryLoading(false); });
    return () => { cancelled = true; };
    // historyLoading is read only on the airline path, where loadingTrigger
    // IS historyLoading — the airline dependency values are unchanged.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showHistory, history, loadingTrigger, point, isFerry, ferryCurrency]);

  // Surcharges are folded into one line so Base + Tax + Surcharges always
  // reconciles to Total. Splitting YQ and YR out would be four rows that
  // only a revenue analyst reads, and they are zero on most fares.
  const surcharges = point.yq + point.yr;
  const stopsLabel =
    point.stops === null ? '' : point.stops === 0 ? 'Nonstop' : `${point.stops} stop${point.stops > 1 ? 's' : ''}`;

  // 9 is the ingest's stand-in for "the feed sent no seat count" — it is not
  // an availability of nine. Showing it would invent a number, so the row is
  // dropped instead. A genuine 9 is hidden too; that is the cost of the feed
  // not distinguishing the two.
  const seatsLabel = point.seats === null || point.seats === 9 ? '' : String(point.seats);

  return (
    <Box
      sx={{
        width: PRICE_CARD_WIDTH,
        boxSizing: 'border-box',
        flexShrink: 0,
        borderRadius: '12px',
        border: 1,
        borderColor: 'divider',
        bgcolor: 'background.paper',
        boxShadow: 4,
        overflow: 'hidden',
        // The series colour reads down the left edge, tying the card to its dot.
        borderLeft: '4px solid',
        borderLeftColor: color,
      }}
    >
      {/* Header — airline, and the two controls. Also the drag handle when
          the card is movable; its buttons keep their own clicks. */}
      <Box
        {...dragHandle}
        sx={{
          display: 'flex',
          alignItems: 'center',
          gap: 0.5,
          px: 1,
          py: 0.25,
          bgcolor: 'action.hover',
          ...(dragHandle && {
            cursor: 'grab',
            '&:active': { cursor: 'grabbing' },
            // Without this a touch drag scrolls the page instead of the card.
            touchAction: 'none',
            userSelect: 'none',
          }),
        }}
      >
        {dragHandle && <DragIndicator sx={{ fontSize: 14, color: 'text.disabled', ml: -0.5, mr: -0.25 }} />}
        {isFerry ? <DirectionsBoat sx={{ fontSize: 14, color }} /> : <FlightTakeoff sx={{ fontSize: 14, color }} />}
        {/* The host carrier's code wears its series colour (brand red);
            competitor codes stay theme ink. */}
        <Typography
          sx={{
            fontSize: 12,
            fontWeight: 700,
            flexGrow: 1,
            ...(point.role === 'reference' && { color }),
          }}
        >
          {point.airline}
          {point.role === 'reference' && (
            <Box component="span" sx={{ ml: 0.5, fontSize: 10, fontWeight: 500, color: 'text.secondary' }}>
              (you)
            </Box>
          )}
        </Typography>
        <Tooltip title={expanded ? 'Collapse' : 'Expand'}>
          <IconButton size="small" onClick={() => setExpanded(v => !v)} sx={{ p: 0.25 }}>
            {expanded ? <ExpandLess sx={{ fontSize: 16 }} /> : <ExpandMore sx={{ fontSize: 16 }} />}
          </IconButton>
        </Tooltip>
        <Tooltip title="Close">
          <IconButton size="small" onClick={onClose} sx={{ p: 0.25 }} aria-label={`Close ${point.airline} details`}>
            <Close sx={{ fontSize: 16 }} />
          </IconButton>
        </Tooltip>
      </Box>

      <Collapse in={expanded}>
        {/* Heading and route share a line — one row fewer on a card that
            floats over the plot. */}
        <Box
          sx={{
            display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: 1, px: 1, pt: 0.5, pb: 0.25,
          }}
        >
          <Typography sx={{ fontSize: 10.5, fontWeight: 600, color: 'text.secondary', whiteSpace: 'nowrap' }}>
            {isFerry ? 'Sailing' : 'Outbound Sector'}
          </Typography>
          <Typography sx={{ fontSize: 12, fontWeight: 600, textAlign: 'right' }}>
            {/* A cruise starts and ends in the same port. */}
            {isFerry && point.origin === point.destination
              ? `${point.origin} (round trip)`
              : <>{point.origin} › {point.destination}</>}
            {/* A competitor's own stations can differ from the market it was
                compared in, so name the market when several are plotted and
                this card could otherwise be attributed to the wrong line. */}
            {showMarket && point.market !== `${point.origin}-${point.destination}` && (
              <Box component="span" sx={{ display: 'block', fontSize: 10, fontWeight: 500, color: 'text.secondary' }}>
                in {point.market.replace('-', ' › ')}
              </Box>
            )}
          </Typography>
        </Box>

        {isFerry ? <FerryRows point={point as CflPricePoint} /> : (
          <>
            <DetailRow label="Departing" value={formatDeparture(point.dep_date, point.dep_time)} tint />
            <DetailRow label="Arriving" value={formatClock(point.arr_time)} />
            <DetailRow label="Duration" value={formatDuration(point.duration_min)} tint />
            <DetailRow label="Flight Number" value={point.flt_num ?? ''} />
            <DetailRow label="Stops" value={point.via ? `${stopsLabel} via ${point.via}` : stopsLabel} tint />
            <DetailRow label="Cabin" value={point.cab_name || point.cab_code || ''} />
            {/* WinAir carries no fare-family code; its branded fare name arrives
                in the booking-class column instead. Preferring ff_code keeps
                this correct for tenants that do send one. */}
            <DetailRow label="Fare Family" value={point.ff_code || point.bkg_class || ''} tint />
            <DetailRow label="Aircraft" value={point.equip_code ?? ''} />
            {seatsLabel && <DetailRow label="Seats" value={seatsLabel} tint />}
          </>
        )}

        {/* Price block */}
        <Box sx={{ borderTop: 1, borderColor: 'divider', mt: 0.25, pt: 0.25 }}>
          <Typography sx={{ fontSize: 10.5, fontWeight: 600, color: 'text.secondary', px: 1 }}>
            {/* Ferry: the row's own currency, which is the one selected. The
                space rides inside the label so the airline line keeps its
                exact text nodes ("Outbound Price ", "(USD)"). */}
            {isFerry ? 'Price ' : 'Outbound Price '}{(point.curr || currency) && `(${point.curr || currency})`}
          </Typography>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', px: 1 }}>
            <Typography sx={{ fontSize: 10.5, color: 'text.secondary' }}>Total</Typography>
            <Typography sx={{ fontSize: 15, lineHeight: 1.3, fontWeight: 700, fontVariantNumeric: 'tabular-nums' }}>
              {money(point.tot_fare)}
            </Typography>
          </Box>
          {isFerry ? <FerrySplit point={point as CflPricePoint} /> : (
            <>
              <DetailRow label="Base" value={money(point.base_fare)} />
              <DetailRow label="Tax" value={money(point.tax)} tint />
              {surcharges > 0 && <DetailRow label="Surcharges" value={money(surcharges)} />}
            </>
          )}
        </Box>

        {/* Footer — provenance and the history toggle */}
        <Box
          sx={{
            borderTop: 1,
            borderColor: 'divider',
            display: 'flex',
            alignItems: 'center',
            gap: 0.5,
            px: 1,
            py: 0.15,
          }}
        >
          <Typography sx={{ fontSize: 10, color: 'text.secondary', flexGrow: 1 }}>
            Seen: {formatSeen(point.cap_date)}
            {point.dbd !== null && (isFerry ? ` (${point.dbd} days left)` : ` (${point.dbd} DBD)`)}
          </Typography>
          <Tooltip title={showHistory ? 'Hide fare history' : 'Show fare history'}>
            <IconButton
              size="small"
              onClick={() => setShowHistory(v => !v)}
              sx={{ p: 0.25, color: showHistory ? color : 'text.secondary' }}
              aria-label="Toggle fare history"
            >
              <ShowChart sx={{ fontSize: 15 }} />
            </IconButton>
          </Tooltip>
        </Box>

        <Collapse in={showHistory}>
          {historyLoading && (
            <Box sx={{ display: 'flex', justifyContent: 'center', py: 1 }}>
              <CircularProgress size={16} sx={{ color: brandInk }} />
            </Box>
          )}
          {historyError && (
            <Typography sx={{ fontSize: 10.5, color: 'error.main', px: 1, py: 0.5 }}>
              {historyError}
            </Typography>
          )}
          {history && !historyLoading && (
            <Sparkline points={history} color={color} noun={isFerry ? 'sailing' : 'flight'} />
          )}
        </Collapse>
      </Collapse>
    </Box>
  );
}

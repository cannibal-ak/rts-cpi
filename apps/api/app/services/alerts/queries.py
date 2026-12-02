"""Pure read queries for the alerts evaluator. No writes, no session ownership.

THE ONE RULE THIS MODULE EXISTS TO ENFORCE: every statement that touches the
snapshot pins `cap_date` to a single value with an equality.

That is not style. Measured on the live dev database against the DA partition:

    cap_date IN (<31-date subquery>) : 968 ms, 900k buffers, 137k disk reads,
                                       14 MB external-merge spill, and a full
                                       scan of the tenant partition
    cap_date = '2026-08-12'          : 5.9 ms, 927 buffers, bitmap index scan

A 164x difference. The planner abandons ix_air_snap_<tenant>_grid the moment
cap_date stops being an equality. So the evaluator runs the aggregate twice —
once per capture — and joins the two small result sets in Python (75 x 75 rows).
Two 10 ms queries plus a dict lookup beat one 968 ms query by two orders of
magnitude, and they cannot spill.

`airline.py:113` documents the same invariant for the grid. Same table, same
reason.

FERRY TENANTS (source kind 'cfl', FJL) read `vw_cfl_fjl_fares`, a flat
one-row-per-fare view, through their own loaders further down. They return the
SAME dataclasses, keyed by ROUTE-MARKET — "<org>-<dest> (<CUR>)" — so the
evaluator runs them through its unchanged grain logic. The cap_date-only
helpers below are shape-agnostic and serve both kinds as they are; the airline
SQL strings are untouched.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.alerts.presets import MAX_WINDOW_DTD, WINDOW_BOUNDS
from app.services.alerts.views import SOURCE_CFL, resolve_view, source_kind

# Departure-horizon buckets, as a SQL expression. Postgres date - date yields a
# 0-based integer number of days.
#
# The bounds are INCLUSIVE of the day named in the label: '00-07' is days 0-7,
# '08-14' is 8-14, '15-30' is 15 onward. Getting this wrong is not cosmetic —
# the bucket string is user-facing (it is a tunable, it is printed verbatim into
# every alert message, and it is baked into scope_key and dedupe_key), so an
# off-by-one silently files a departure 7 days out under "08–14 days out".
# An earlier version used < 7 / < 14, which shifted every bucket a day early.
# Generated from the ladder so the labels and the SQL cannot drift. The bounds
# are ascending and contiguous, so testing `<= hi` in order assigns each day to
# exactly one bucket. The final branch is an ELSE rather than another WHEN for
# the same reason the hand-written version used one: the WHERE clause already
# bounds the scan at MAX_WINDOW_DTD, so nothing can fall past it.
_BUCKET_SQL = "\n".join(
    ["        CASE"]
    + [f"             WHEN ref_dep_date - cap_date <= {hi} THEN '{label}'"
       for label, _, hi in WINDOW_BOUNDS[:-1]]
    + [f"             ELSE '{WINDOW_BOUNDS[-1][0]}' END"]
)

# The same ladder for the ferry view, whose departure date is `travel_date`.
# Built from WINDOW_BOUNDS exactly as _BUCKET_SQL is, so the two kinds can never
# disagree about which bucket a day falls in. (The view's own `dtd_bucket`
# column is the DASHBOARD's five-bucket set, '31-60' / '60+', which is not the
# alert ladder — deliberately not used here.)
_CFL_BUCKET_SQL = "\n".join(
    ["        CASE"]
    + [f"             WHEN travel_date - cap_date <= {hi} THEN '{label}'"
       for label, _, hi in WINDOW_BOUNDS[:-1]]
    + [f"             ELSE '{WINDOW_BOUNDS[-1][0]}' END"]
)

# Rows every ferry loader reads. Two exclusions, both load-bearing:
#   * org <> dest drops CRUISES (a round trip from and back to one port). They
#     are not a crossing anyone competes on head to head, and their fare is a
#     multi-night package that would sit in the same min() as a crossing.
#   * currency IS NOT NULL — a fare with no currency cannot be placed in a
#     route-market, and the whole design rests on every key carrying exactly
#     one currency. (Never NULL on dev today; the guard keeps it that way.)
_CFL_SCOPE_SQL = """
               AND org <> dest
               AND currency IS NOT NULL"""

_CFL_ROUTE_CURRENCY = re.compile(r"^.+-.+ \(([A-Z]{3})\)$")


def cfl_route_label(org: str, dest: str, currency: str) -> str:
    """The ferry route-market key: "Kristiansand-Hirtshals (NOK)".

    One key per (crossing, currency). FJL fares are per-currency ROWS — the
    Norwegian, Danish and German websites each quote the same sailing in their
    own currency, never converted — so a key on the crossing alone would put a
    NOK fare and a EUR fare into one min() and one rank. With the currency in
    the key, every scope key, dedupe key, payload, message and rank the
    evaluator builds is single-currency by construction, with no change to its
    grain logic. The org-dest half matches the airline route form, so the feed
    filter and the settings pickers treat it like any other route string.
    """
    return f"{org}-{dest} ({currency})"


def cfl_route_currency(route: str | None) -> str | None:
    """The currency a route-market key carries, or None if it is not one."""
    m = _CFL_ROUTE_CURRENCY.match(route or "")
    return m.group(1) if m else None


@dataclass(frozen=True)
class CompetitorFare:
    """One competitor's cheapest available fare on a route x window."""
    route: str
    origin: str
    destination: str
    window: str
    competitor: str
    fare: float
    currency: str | None
    observations: int


@dataclass(frozen=True)
class OwnFare:
    """Our own cheapest available fare on a route x window.

    Aggregated INDEPENDENTLY of comp_al, which is the crux of the position
    rules. Every snapshot row pairs us against exactly one competitor, so our
    fare is replicated across the competitor fan-out; grouping by route and
    window alone collapses that back to the single true cheapest fare we offer.
    """
    route: str
    origin: str
    destination: str
    window: str
    fare: float
    currency: str | None
    competitor_count: int


@dataclass(frozen=True)
class ServiceCompetitorDay:
    """One competitor's cheapest product on one departure day."""
    competitor: str
    stops: int | None          # outbound + return for RT, outbound for OW
    fare: float | None
    currency: str | None


@dataclass(frozen=True)
class ServiceDay:
    """What we and the market offer on ONE departure day of a route x window.

    The three-state service model this feed actually encodes:

        ref_flt_num <> '' and ref_tot_fare > 0   we are selling
        ref_flt_num <> '' and ref_tot_fare = 0   we fly it, no fare loaded/left
        ref_flt_num =  ''                        no flight at all

    `ref_flt_num` is varchar NOT NULL and its no-flight marker is the EMPTY
    STRING, never NULL -- 426,487 of JY's 1,096,690 rows, and zero NULLs in the
    whole table. Written as `IS NOT NULL` this reads true for every row and the
    gap rule reports nothing, silently, forever.

    Note this deliberately does NOT reuse routers.airline._AVAILABILITY_STATUS_CASE,
    which tests `ref_stops IS NULL` for the same distinction. That proxy is fine
    for the Latest Prices panel, which only ever renders recent captures, but it
    drifts on history: `ref_stops` went unpopulated for whole months, so in July
    2026 it calls 17,972 JY rows "sold out" that carry no flight number at all.
    Alerts backfill over that history, so they read the schedule column direct.
    The two agree to within 61 rows a month wherever stops are populated.

    `own_stops_complete` is false when any itinerary we have on sale that day
    publishes no stop count. min() ignores NULLs, and ignoring them on OUR side
    biases toward a higher own-stop count -- that is, toward a false "we are
    disadvantaged". ref_stops is populated in 32% of JY rows overall and in ZERO
    of April 2026's 251,233.
    """
    dep_date: date
    own_scheduled: bool
    own_on_sale: bool
    own_stops: int | None
    own_stops_complete: bool
    own_fare: float | None
    currency: str | None
    competitors: tuple[ServiceCompetitorDay, ...]


@dataclass(frozen=True)
class ServiceCell:
    """One route x trip type x departure window, at day resolution."""
    route: str
    origin: str
    destination: str
    trip_type: str
    window: str
    days: tuple[ServiceDay, ...]          # ascending by dep_date


@dataclass(frozen=True)
class ServiceAggregate:
    """Availability and itinerary shape for ONE capture, at departure-day grain.

    Kept out of load_capture on purpose: its natural grain is the departure DAY,
    and both rules that read it need per-day counts a window-level aggregate
    cannot reconstruct. Folding it into that UNION would also change a row shape
    three shipped handlers already read.
    """
    cap_date: date
    cells: dict[tuple[str, str, str], ServiceCell]   # (route, window, trip_type)

    @property
    def group_count(self) -> int:
        return len(self.cells)


@dataclass(frozen=True)
class CaptureAggregate:
    cap_date: date
    competitors: dict[tuple[str, str, str], CompetitorFare]  # (route, window, comp)
    own: dict[tuple[str, str], OwnFare]                      # (route, window)
    # Attached by the evaluator only when a rule that reads it is active, so a
    # tenant running just the three price rules pays nothing for it.
    service: "ServiceAggregate | None" = None

    @property
    def group_count(self) -> int:
        return len(self.competitors) + len(self.own)


def _f(value) -> float | None:
    """Decimal -> float.

    min(comp_tot_fare) comes back as Decimal, and json.dumps raises on Decimal.
    Every number that can reach a payload goes through here.
    """
    return None if value is None else float(value)


def latest_cap_date(db: Session, tenant_code: str, before: date | None = None) -> date | None:
    """Newest capture date present, optionally strictly before a given date.

    Anchoring on the data rather than the wall clock is not a demo
    accommodation — it is simply correct. Real feeds skip weekends and holidays
    (DA has no 2026-08-08 or 2026-08-09), so `CURRENT_DATE - 1` would produce
    nothing every Monday for every tenant.

    Index-only scan on ix_air_snap_<tenant>_grid; measured 0.064 ms.
    """
    view = resolve_view(tenant_code)
    if before is None:
        sql = f"SELECT max(cap_date) FROM {view}"
        params = {}
    else:
        sql = f"SELECT max(cap_date) FROM {view} WHERE cap_date < :before"
        params = {"before": before}
    return db.execute(text(sql), params).scalar()


def recent_cap_dates(
    db: Session, tenant_code: str, limit: int = 400, before: date | None = None
) -> list[date]:
    """Capture dates, newest first, optionally only those before a given date.

    `before` is not a convenience. Callers that need the captures preceding a
    SPECIFIC capture (the baseline search) must push that bound into SQL rather
    than fetching the newest N overall and filtering in Python: for any target
    older than those N, the filter empties the list and the caller concludes
    there is no baseline when in fact there are hundreds.
    """
    view = resolve_view(tenant_code)
    where = "WHERE cap_date < :before" if before is not None else ""
    params: dict = {"lim": limit}
    if before is not None:
        params["before"] = before
    rows = db.execute(
        text(f"SELECT DISTINCT cap_date FROM {view} {where} ORDER BY cap_date DESC LIMIT :lim"),
        params,
    ).scalars().all()
    return list(rows)


def capture_row_counts(db: Session, tenant_code: str, cap_dates: list[date]) -> dict[date, int]:
    """Row count per capture, for the completeness guard.

    A literal IN list of bound dates is fine here — it is the *subquery* form
    that makes the planner give up on the partial index, and this reads the
    grouped counts rather than the fare columns.
    """
    if not cap_dates:
        return {}
    view = resolve_view(tenant_code)
    rows = db.execute(
        text(f"""
            SELECT cap_date, count(*) AS n
              FROM {view}
             WHERE cap_date = ANY(CAST(:dates AS date[]))
             GROUP BY cap_date
        """),
        {"dates": [d.isoformat() for d in cap_dates]},
    ).all()
    return {r.cap_date: int(r.n) for r in rows}


def capture_row_counts_since(db: Session, tenant_code: str, since: date) -> dict[date, int]:
    """Row count per capture from `since` onward — the backfill's completeness input.

    A single range scan rather than one pinned count per capture: this reads
    only cap_date, so it stays an index-only scan on ix_air_snap_<tenant>_grid.
    Measured at 112 ms over 60 captures with no spill. The cap_date-equality
    invariant applies to the *fare aggregates*, which touch the wide columns;
    counting the index key over a range does not degenerate the same way.
    """
    view = resolve_view(tenant_code)
    rows = db.execute(
        text(f"""
            SELECT cap_date, count(*) AS n
              FROM {view}
             WHERE cap_date >= :since
             GROUP BY cap_date
        """),
        {"since": since},
    ).all()
    return {r.cap_date: int(r.n) for r in rows}


def load_capture(db: Session, tenant_code: str, cap_date: date) -> CaptureAggregate:
    """Both aggregate grains for ONE pinned capture date, in one scan.

    `base` is MATERIALIZED so the two aggregates share a single pass over the
    partition rather than scanning it twice. The two result shapes are unioned
    with a discriminator instead of joined, because they have different
    cardinality — competitors are per route x window x carrier, ours is per
    route x window.

    The `> 0` filters are the no-fare exclusion. A fare of 0.00 in this feed
    means "no fare / not on sale", not a price of zero. Applying it inside the
    aggregate's WHERE (rather than wrapping in NULLIF) is what keeps the partial
    index ix_air_snap_<tenant>_pricerec usable, and correctly makes a group with
    no priced inventory vanish rather than report 0.00.
    """
    if source_kind(tenant_code) == SOURCE_CFL:
        return _load_capture_cfl(db, tenant_code, cap_date)
    view = resolve_view(tenant_code)
    sql = f"""
        WITH base AS MATERIALIZED (
            SELECT ref_org, ref_dst,
                   {_BUCKET_SQL} AS bkt,
                   comp_al, ref_curr, comp_curr, ref_tot_fare, comp_tot_fare
              FROM {view}
             WHERE cap_date = :cap
               AND ref_dep_date >= cap_date
               AND ref_dep_date <= cap_date + :horizon
        ),
        comp_agg AS (
            SELECT ref_org, ref_dst, bkt, comp_al,
                   min(comp_tot_fare) AS fare,
                   min(comp_curr)     AS curr,
                   count(*)           AS obs
              FROM base
             WHERE comp_tot_fare > 0
             GROUP BY 1, 2, 3, 4
        ),
        da_agg AS (
            SELECT ref_org, ref_dst, bkt,
                   min(ref_tot_fare)       AS fare,
                   min(ref_curr)           AS curr,
                   count(DISTINCT comp_al) AS competitor_count,
                   count(*)                AS obs
              FROM base
             WHERE ref_tot_fare > 0
             GROUP BY 1, 2, 3
        )
        SELECT 'comp' AS kind, ref_org, ref_dst, bkt, comp_al,
               fare, curr, NULL::bigint AS competitor_count, obs
          FROM comp_agg
        UNION ALL
        SELECT 'own', ref_org, ref_dst, bkt, NULL,
               fare, curr, competitor_count, obs
          FROM da_agg
    """
    rows = db.execute(text(sql), {"cap": cap_date, "horizon": MAX_WINDOW_DTD}).all()

    competitors: dict[tuple[str, str, str], CompetitorFare] = {}
    own: dict[tuple[str, str], OwnFare] = {}

    for r in rows:
        route = f"{r.ref_org}-{r.ref_dst}"
        if r.kind == "comp":
            competitors[(route, r.bkt, r.comp_al)] = CompetitorFare(
                route=route, origin=r.ref_org, destination=r.ref_dst,
                window=r.bkt, competitor=r.comp_al,
                fare=_f(r.fare), currency=r.curr, observations=int(r.obs),
            )
        else:
            own[(route, r.bkt)] = OwnFare(
                route=route, origin=r.ref_org, destination=r.ref_dst,
                window=r.bkt, fare=_f(r.fare), currency=r.curr,
                competitor_count=int(r.competitor_count or 0),
            )

    return CaptureAggregate(cap_date=cap_date, competitors=competitors, own=own)


def load_service_capture(db: Session, tenant_code: str, cap_date: date) -> ServiceAggregate:
    """Availability + itinerary shape for ONE pinned capture, at day grain.

    Same invariant as load_capture, for the same measured reason: cap_date is an
    equality and nothing else. Same 30-day departure horizon, so a day count
    here means the same span a window means there.

    Two row kinds unioned with a discriminator rather than joined, because they
    have different cardinality -- ours is per departure day, theirs is per
    departure day per carrier.

    ROUND-TRIP STOPS ARE THE SUM OF BOTH LEGS. On JY, our return leg is nonstop
    on every single round-trip row (max(ref_ret_stops) = 0) while competitors'
    run to four stops, so comparing outbound only understates our own advantage
    and suppresses genuine recoveries: six of thirty round-trip cells change
    verdict once the return leg counts.

    trip_type is part of the grain, not a filter. Mixing the products collapses
    min(stops) onto the one-way value -- measured on JY, mixed OW+RT scores
    identically to one-way alone, with every round-trip row invisible.

    Competitor presence is a PRICED fare, never a flight number: 13,642 JY rows
    carry a blank comp_flt_num and a real fare.

    Measured 46 ms warm on JY (776 rows out, HashAggregate, no sort, no spill).
    """
    if source_kind(tenant_code) == SOURCE_CFL:
        return _load_service_capture_cfl(db, tenant_code, cap_date)
    view = resolve_view(tenant_code)
    sql = f"""
        WITH base AS MATERIALIZED (
            SELECT ref_org, ref_dst, trip_type,
                   {_BUCKET_SQL} AS bkt,
                   ref_dep_date, comp_al,
                   ref_flt_num, ref_tot_fare, ref_curr,
                   comp_tot_fare, comp_curr,
                   CASE WHEN trip_type = 'RT'
                        THEN ref_stops  + COALESCE(ref_ret_stops, 0)
                        ELSE ref_stops  END AS own_legs,
                   CASE WHEN trip_type = 'RT'
                        THEN comp_stops + COALESCE(comp_ret_stops, 0)
                        ELSE comp_stops END AS comp_legs
              FROM {view}
             WHERE cap_date = :cap
               AND ref_dep_date >= cap_date
               AND ref_dep_date <= cap_date + :horizon
        ),
        own_day AS (
            SELECT ref_org, ref_dst, trip_type, bkt, ref_dep_date,
                   bool_or(ref_flt_num <> '')                        AS scheduled,
                   bool_or(ref_flt_num <> '' AND ref_tot_fare > 0)   AS on_sale,
                   min(own_legs)     FILTER (WHERE ref_tot_fare > 0) AS stops,
                   bool_and(own_legs IS NOT NULL)
                                     FILTER (WHERE ref_tot_fare > 0) AS stops_complete,
                   min(ref_tot_fare) FILTER (WHERE ref_tot_fare > 0) AS fare,
                   min(ref_curr)     FILTER (WHERE ref_tot_fare > 0) AS curr
              FROM base
             GROUP BY 1, 2, 3, 4, 5
        ),
        comp_day AS (
            SELECT ref_org, ref_dst, trip_type, bkt, ref_dep_date, comp_al,
                   min(comp_legs)     FILTER (WHERE comp_tot_fare > 0) AS stops,
                   min(comp_tot_fare) FILTER (WHERE comp_tot_fare > 0) AS fare,
                   min(comp_curr)     FILTER (WHERE comp_tot_fare > 0) AS curr
              FROM base
             WHERE comp_al <> ''
             GROUP BY 1, 2, 3, 4, 5, 6
            HAVING count(*) FILTER (WHERE comp_tot_fare > 0) > 0
        )
        SELECT 'own'::text AS kind, ref_org, ref_dst, trip_type, bkt, ref_dep_date,
               NULL::varchar AS comp_al,
               scheduled, on_sale, stops_complete, stops, fare, curr
          FROM own_day
        UNION ALL
        SELECT 'comp', ref_org, ref_dst, trip_type, bkt, ref_dep_date,
               comp_al,
               NULL::boolean, NULL::boolean, NULL::boolean, stops, fare, curr
          FROM comp_day
    """
    rows = db.execute(text(sql), {"cap": cap_date, "horizon": MAX_WINDOW_DTD}).all()

    # Our rows define the day set; competitor rows attach to it. A departure day
    # nobody quoted for us simply does not exist as far as these rules are
    # concerned -- it is absence of data, not absence of service.
    own: dict[tuple[str, str, str], dict] = {}
    comps: dict[tuple[str, str, str], dict] = {}
    meta: dict[tuple[str, str, str], tuple[str, str]] = {}

    for r in rows:
        route = f"{r.ref_org}-{r.ref_dst}"
        key = (route, r.bkt, r.trip_type)
        meta.setdefault(key, (r.ref_org, r.ref_dst))
        if r.kind == "own":
            own.setdefault(key, {})[r.ref_dep_date] = {
                "own_scheduled": bool(r.scheduled),
                "own_on_sale": bool(r.on_sale),
                "own_stops": None if r.stops is None else int(r.stops),
                "own_stops_complete": bool(r.stops_complete),
                "own_fare": _f(r.fare),
                "currency": r.curr,
            }
        else:
            comps.setdefault(key, {}).setdefault(r.ref_dep_date, []).append(
                ServiceCompetitorDay(
                    competitor=r.comp_al,
                    stops=None if r.stops is None else int(r.stops),
                    fare=_f(r.fare), currency=r.curr,
                )
            )

    cells: dict[tuple[str, str, str], ServiceCell] = {}
    for key, day_map in own.items():
        route, window, trip = key
        origin, destination = meta[key]
        by_day = comps.get(key, {})
        cells[key] = ServiceCell(
            route=route, origin=origin, destination=destination,
            trip_type=trip, window=window,
            days=tuple(
                ServiceDay(
                    dep_date=d,
                    competitors=tuple(sorted(by_day.get(d, ()),
                                             key=lambda c: c.competitor)),
                    **day_map[d],
                )
                for d in sorted(day_map)
            ),
        )

    return ServiceAggregate(cap_date=cap_date, cells=cells)


# ─────────────────────────────────────────────────────────────
# Ferry (source kind 'cfl') loaders — vw_cfl_fjl_fares
# ─────────────────────────────────────────────────────────────

def _load_capture_cfl(db: Session, tenant_code: str, cap_date: date) -> CaptureAggregate:
    """load_capture for the flat ferry view: same dataclasses, route-market keys.

    The airline view pairs our fare and one competitor's on every row; this one
    has a row per operator per sailing per point of sale, with `role` saying
    whose fare it is. So "ours" is role = 'reference' (Fjord Line), aggregated
    on its own rows — there is no competitor fan-out to collapse — and
    `competitor_count` is the number of distinct competitor operators the feed
    carries on that route-market and window, priced or not: the same
    "who is in the comparison" meaning the airline count has.

    Everything groups by currency as well as the crossing and is labelled
    with cfl_route_label, so one key never holds two currencies. Fare NULL is
    the view's no-fare marker (NULLIF(total_fare, 0)); `fare > 0` drops it and
    any non-positive value, exactly as the airline `> 0` filters do. Pinned to
    one cap_date like every aggregate in this module; the FJL partial index
    ix_cfl_snap_fjl_grid serves the pin.

    Competitor-only crossings (Larvik-Hirtshals: Color Line only) keep their
    competitor rows — a rival's price move on a substitute crossing is still
    news to comp_price_move — but produce no OwnFare, so the position rule
    never ranks us on a route we do not sail.
    """
    view = resolve_view(tenant_code)
    sql = f"""
        WITH base AS MATERIALIZED (
            SELECT org, dest, currency, role, operator,
                   {_CFL_BUCKET_SQL} AS bkt,
                   fare
              FROM {view}
             WHERE cap_date = :cap
               AND travel_date >= cap_date
               AND travel_date <= cap_date + :horizon{_CFL_SCOPE_SQL}
        ),
        comp_agg AS (
            SELECT org, dest, currency, bkt, operator,
                   min(fare) AS fare,
                   count(*)  AS obs
              FROM base
             WHERE role = 'competitor' AND fare > 0
             GROUP BY 1, 2, 3, 4, 5
        ),
        comp_set AS (
            SELECT org, dest, currency, bkt,
                   count(DISTINCT operator) AS n
              FROM base
             WHERE role = 'competitor'
             GROUP BY 1, 2, 3, 4
        ),
        own_agg AS (
            SELECT org, dest, currency, bkt,
                   min(fare) AS fare,
                   count(*)  AS obs
              FROM base
             WHERE role = 'reference' AND fare > 0
             GROUP BY 1, 2, 3, 4
        )
        SELECT 'comp' AS kind, org, dest, currency, bkt, operator,
               fare, NULL::bigint AS competitor_count, obs
          FROM comp_agg
        UNION ALL
        SELECT 'own', o.org, o.dest, o.currency, o.bkt, NULL,
               o.fare, COALESCE(c.n, 0), o.obs
          FROM own_agg o
          LEFT JOIN comp_set c USING (org, dest, currency, bkt)
    """
    rows = db.execute(text(sql), {"cap": cap_date, "horizon": MAX_WINDOW_DTD}).all()

    competitors: dict[tuple[str, str, str], CompetitorFare] = {}
    own: dict[tuple[str, str], OwnFare] = {}

    for r in rows:
        route = cfl_route_label(r.org, r.dest, r.currency)
        if r.kind == "comp":
            competitors[(route, r.bkt, r.operator)] = CompetitorFare(
                route=route, origin=r.org, destination=r.dest,
                window=r.bkt, competitor=r.operator,
                fare=_f(r.fare), currency=r.currency, observations=int(r.obs),
            )
        else:
            own[(route, r.bkt)] = OwnFare(
                route=route, origin=r.org, destination=r.dest,
                window=r.bkt, fare=_f(r.fare), currency=r.currency,
                competitor_count=int(r.competitor_count or 0),
            )

    return CaptureAggregate(cap_date=cap_date, competitors=competitors, own=own)


def _load_service_capture_cfl(
    db: Session, tenant_code: str, cap_date: date
) -> ServiceAggregate:
    """load_service_capture for the ferry view: same dataclasses, route-market keys.

    The airline feed writes a row for a departure day even when we have no
    flight (blank ref_flt_num), which is what lets "no flight at all" be
    counted. The ferry view has rows only for sailings an operator actually
    lists, so the DAY SET here is every departure day any operator lists on a
    route-market, inside the cells where we sail at all:

        a cell        = (route-market, window, trip type) on a route-market and
                        trip type where we list at least one sailing in this
                        capture — so Color Line's Larvik-Hirtshals, which we do
                        not sail, never reports a "gap" of ours
        own_scheduled = we list a sailing that day, closed ones included
        own_on_sale   = we list a PRICED sailing that day
        competitors   = operators with a priced sailing that day

    A day only a competitor lists is therefore "unscheduled" for us — the
    ferry reading of the airline "no flight" day — and a day we list only as
    closed or unpriced is "scheduled with no fare". There are no stop counts in
    a ferry feed: stops stay None, stops_disadvantage is never offered for this
    source, and a None own_stops would make it inert regardless.
    """
    view = resolve_view(tenant_code)
    sql = f"""
        WITH base AS MATERIALIZED (
            SELECT org, dest, currency, trip_type, role, operator,
                   {_CFL_BUCKET_SQL} AS bkt,
                   travel_date, fare
              FROM {view}
             WHERE cap_date = :cap
               AND travel_date >= cap_date
               AND travel_date <= cap_date + :horizon{_CFL_SCOPE_SQL}
        ),
        own_cells AS (
            SELECT DISTINCT org, dest, currency, trip_type
              FROM base
             WHERE role = 'reference'
        ),
        cell_base AS (
            SELECT b.*
              FROM base b
              JOIN own_cells USING (org, dest, currency, trip_type)
        ),
        own_day AS (
            SELECT org, dest, currency, trip_type, bkt, travel_date,
                   bool_or(role = 'reference')                             AS scheduled,
                   bool_or(role = 'reference' AND COALESCE(fare, 0) > 0)   AS on_sale,
                   min(fare) FILTER (WHERE role = 'reference' AND fare > 0) AS fare
              FROM cell_base
             GROUP BY 1, 2, 3, 4, 5, 6
        ),
        comp_day AS (
            SELECT org, dest, currency, trip_type, bkt, travel_date, operator,
                   min(fare) FILTER (WHERE fare > 0) AS fare
              FROM cell_base
             WHERE role = 'competitor'
             GROUP BY 1, 2, 3, 4, 5, 6, 7
            HAVING count(*) FILTER (WHERE fare > 0) > 0
        )
        SELECT 'own'::text AS kind, org, dest, currency, trip_type, bkt, travel_date,
               NULL::text AS operator, scheduled, on_sale, fare
          FROM own_day
        UNION ALL
        SELECT 'comp', org, dest, currency, trip_type, bkt, travel_date,
               operator, NULL::boolean, NULL::boolean, fare
          FROM comp_day
    """
    rows = db.execute(text(sql), {"cap": cap_date, "horizon": MAX_WINDOW_DTD}).all()

    own: dict[tuple[str, str, str], dict] = {}
    comps: dict[tuple[str, str, str], dict] = {}
    meta: dict[tuple[str, str, str], tuple[str, str]] = {}

    for r in rows:
        route = cfl_route_label(r.org, r.dest, r.currency)
        key = (route, r.bkt, r.trip_type)
        meta.setdefault(key, (r.org, r.dest))
        if r.kind == "own":
            fare = _f(r.fare)
            own.setdefault(key, {})[r.travel_date] = {
                "own_scheduled": bool(r.scheduled),
                "own_on_sale": bool(r.on_sale),
                "own_stops": None,
                "own_stops_complete": False,
                "own_fare": fare,
                # As on the airline side: the currency of OUR priced fare.
                "currency": r.currency if fare is not None else None,
            }
        else:
            comps.setdefault(key, {}).setdefault(r.travel_date, []).append(
                ServiceCompetitorDay(
                    competitor=r.operator, stops=None,
                    fare=_f(r.fare), currency=r.currency,
                )
            )

    cells: dict[tuple[str, str, str], ServiceCell] = {}
    for key, day_map in own.items():
        route, window, trip = key
        origin, destination = meta[key]
        by_day = comps.get(key, {})
        cells[key] = ServiceCell(
            route=route, origin=origin, destination=destination,
            trip_type=trip, window=window,
            days=tuple(
                ServiceDay(
                    dep_date=d,
                    competitors=tuple(sorted(by_day.get(d, ()),
                                             key=lambda c: c.competitor)),
                    **day_map[d],
                )
                for d in sorted(day_map)
            ),
        )

    return ServiceAggregate(cap_date=cap_date, cells=cells)


def cfl_options(db: Session, tenant_code: str) -> tuple[list[str], list[str], int | None]:
    """(route-markets, competitor operators, quote horizon) of the newest capture.

    The ferry half of the settings pickers. Same rule as the airline options —
    what the LATEST capture carries — and the same pinned-cap_date shape, read
    with the loaders' own scope (crossings only, currency known) so a picker
    can only offer a key the evaluator can actually produce. Competitor-only
    crossings are included: comp_price_move and comp_price_threshold can watch
    them even though the position rule never ranks us there.
    """
    view = resolve_view(tenant_code)
    cap = db.execute(text(f"SELECT max(cap_date) FROM {view}")).scalar()
    if cap is None:
        return [], [], None
    rows = db.execute(
        text(f"""
            SELECT DISTINCT org, dest, currency,
                   CASE WHEN role = 'competitor' THEN operator END AS competitor
              FROM {view}
             WHERE cap_date = :cap{_CFL_SCOPE_SQL}
        """),
        {"cap": cap},
    ).all()
    horizon = db.execute(
        text(f"""
            SELECT max(travel_date - cap_date)
              FROM {view}
             WHERE cap_date = :cap{_CFL_SCOPE_SQL}
        """),
        {"cap": cap},
    ).scalar()
    routes = sorted({cfl_route_label(r.org, r.dest, r.currency) for r in rows})
    comps = sorted({r.competitor for r in rows if r.competitor})
    return routes, comps, horizon


def cfl_feed_row_counts(
    db: Session, tenant_code: str, cap_dates: list[date]
) -> dict[date, dict[tuple[str, str, str, str], int]]:
    """Rows per FEED — (org, dest, currency, operator) — per capture.

    The ferry completeness guard's input (evaluator._cfl_judge). A ferry scrape
    goes partial by dropping whole feeds, which a total row count cannot see,
    so the guard needs the count broken down. Same scope as the loaders
    (crossings, currency known), so a cruise or a Monday-only route can never
    vote on whether the daily core arrived. A bound date array, exactly like
    capture_row_counts, so the cap_date index serves it.
    """
    if not cap_dates:
        return {}
    view = resolve_view(tenant_code)
    rows = db.execute(
        text(f"""
            SELECT cap_date, org, dest, currency, operator, count(*) AS n
              FROM {view}
             WHERE cap_date = ANY(CAST(:dates AS date[])){_CFL_SCOPE_SQL}
             GROUP BY 1, 2, 3, 4, 5
        """),
        {"dates": [d.isoformat() for d in cap_dates]},
    ).all()
    out: dict[date, dict[tuple[str, str, str, str], int]] = {}
    for r in rows:
        out.setdefault(r.cap_date, {})[(r.org, r.dest, r.currency, r.operator)] = int(r.n)
    return out


def last_emitted_state(
    db: Session, tenant_id: str, scope_key: str, before: date
) -> str | None:
    """The state most recently recorded for a scope, for edge-triggered rules.

    One indexed probe into alert_event via ix_alert_event_scope_observed. There
    are at most ~29 position scopes per capture, so this is cheaper than any
    extra state table would be — and it cannot drift from the events, because it
    *is* the events.
    """
    return db.execute(
        text("""
            SELECT payload ->> 'state'
              FROM alert_event
             WHERE tenant_id = CAST(:tid AS uuid)
               AND scope_key = :scope
               AND observed_at < :before
             ORDER BY observed_at DESC, triggered_at DESC
             LIMIT 1
        """),
        {"tid": tenant_id, "scope": scope_key, "before": before},
    ).scalar()

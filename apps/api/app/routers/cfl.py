"""CFL endpoints — tenant-aware DB queries with filter hardening."""

from fastapi import APIRouter, Query, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import select, func, distinct, text
from datetime import datetime
import io
import re
from openpyxl import Workbook
from fastapi.responses import StreamingResponse

from app.core.cache import cached
from app.core.deps import get_tenant_db, sanitize_filter, sanitize_date, get_user_roles, get_user_identity, is_platform_admin
from app.models.cfl import CflCpiSnapshot
from app.schemas.common import PaginatedResponse, PageInfo
from app.schemas.airline import PriceHistoryPointOut, PriceHistoryResponse
from app.schemas.cfl import CflSnapshotOut
from app.schemas.cfl_prices import CflPricePointOut, CflPricePointsResponse
from app.schemas.filters import FilterMetadataOut

router = APIRouter(
    prefix="/api/v1/cfl",
    tags=["cfl"],
)

# Mirrors airline.py — see the rationale there.
MAX_PAGE_SIZE = 1000

# See the rationale in airline.py — ix_cfl_snap_fjl_grid makes max(cap_date) an
# index scan, so a short window costs nothing and keeps new dates visible.
_LATEST_DATE_TTL = 60.0
_COUNT_TTL = 60.0
_METADATA_TTL = 300.0


def _latest_date(db: Session, view_name: str, column: str) -> str | None:
    """Newest value of `column` in the tenant view, memoised briefly."""
    def _produce() -> str | None:
        val = db.execute(text(f"SELECT max({column}) FROM {view_name}")).scalar()
        return val.isoformat() if val else None

    return cached(("latest_date", view_name, column), _LATEST_DATE_TTL, _produce)


def _cached_count(db: Session, view_name: str, where_str: str, filter_params: dict) -> int:
    """count(*) memoised on the exact filter set."""
    key = ("count", view_name, where_str, tuple(sorted(filter_params.items())))

    def _produce() -> int:
        return db.execute(text(f"SELECT count(*) FROM {view_name} {where_str}"),
                          filter_params).scalar() or 0

    return cached(key, _COUNT_TTL, _produce)


@router.get("/snapshots", response_model=PaginatedResponse[CflSnapshotOut])
def list_snapshots(
    db: Session = Depends(get_tenant_db),
    user_roles: list[str] = Depends(get_user_roles),
    user_identity: str = Depends(get_user_identity),
    tenant: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    file_date: str | None = None,
    operator: str | None = None,
    with_total: bool = Query(True, description="Set false to skip count(*) on repeat pages."),
):
    # Enforce tenant scoping — only FJL users and platform admins may access CFL data
    if not is_platform_admin(user_identity, user_roles):
        if user_identity != "FJL":
            raise HTTPException(status_code=403, detail="Not Authorized")
    if tenant and tenant != "FJL":
        raise HTTPException(status_code=400, detail="Invalid tenant for CFL module")
    view_name = "vw_cfl_cpi_fjl_snapshot"

    file_date = sanitize_date(file_date, "file_date")
    operator = sanitize_filter(operator, "operator")

    # Never emit a query without a cap_date equality — an absent file_date
    # previously produced an empty WHERE and a full table scan. See airline.py.
    if not file_date:
        file_date = _latest_date(db, view_name, "cap_date")
        if file_date is None:
            return PaginatedResponse(
                items=[],
                page_info=PageInfo(total=0, page=page, page_size=page_size,
                                   has_next=False, applied_file_date=None),
            )

    where_clauses = ["cap_date = :file_date"]
    filter_params: dict = {"file_date": file_date}

    if operator:
        where_clauses.append("source = :operator")
        filter_params["operator"] = operator

    where_str = f"WHERE {' AND '.join(where_clauses)}"
    params = {**filter_params, "limit": page_size, "offset": (page - 1) * page_size}

    # `id` tiebreaker — (cap_date, cap_time) is not unique, so paging without it
    # can duplicate and drop rows. See airline.py.
    data_sql = text(f"SELECT * FROM {view_name} {where_str} "
                    "ORDER BY cap_date DESC, cap_time DESC, id DESC LIMIT :limit OFFSET :offset")
    rows = db.execute(data_sql, params).mappings().all()

    total = _cached_count(db, view_name, where_str, filter_params) if with_total else 0

    return PaginatedResponse(
        items=rows,
        page_info=PageInfo(total=total, page=page, page_size=page_size,
                           has_next=((page - 1) * page_size + page_size) < total,
                           applied_file_date=file_date,
                           total_is_cached=not with_total),
    )


@router.get("/filter-metadata", response_model=list[FilterMetadataOut])
def get_filter_metadata(
    db: Session = Depends(get_tenant_db),
    user_roles: list[str] = Depends(get_user_roles),
    user_identity: str = Depends(get_user_identity),
    tenant: str | None = Query(None),
):
    # Enforce tenant scoping — only FJL users and platform admins may access CFL metadata
    if not is_platform_admin(user_identity, user_roles):
        if user_identity != "FJL":
            raise HTTPException(status_code=403, detail="Not Authorized")

    # The DISTINCT sweep below ran uncached on every grid mount — memoised
    # 300s to match airline/velocity metadata. Single-tenant module, so the
    # view name alone is a sufficient key.
    view_name = "vw_cfl_cpi_fjl_snapshot"

    def _produce() -> list[dict]:
        result = []

        # Date list — sourced from the SAME tenant view the grid queries, keyed on
        # cap_date (the column the snapshots filter matches). Previously this merged
        # filename-parsed dates + DISTINCT report_date; a date could be offered
        # whose rows carry a different cap_date, giving an empty grid on select.
        # Enumerating cap_date guarantees every option returns rows.
        file_dates = db.execute(text(
            f"SELECT DISTINCT cap_date FROM {view_name} WHERE cap_date IS NOT NULL "
            "ORDER BY cap_date DESC"
        )).scalars().all()
        all_dates = [d.isoformat() for d in file_dates]
        if not all_dates:
            all_dates = ["No file dates available"]

        result.append({"field": "file_date", "label": "File Date", "values": all_dates})

        return result

    return cached(("cfl_filter_meta", view_name), _METADATA_TTL, _produce)


@router.get("/export")
def export_snapshots(
    db: Session = Depends(get_tenant_db),
    user_roles: list[str] = Depends(get_user_roles),
    user_identity: str = Depends(get_user_identity),
    tenant: str | None = Query(None),
    file_date: str | None = None,
    operator: str | None = None,
):
    # Enforce tenant scoping — only FJL users and platform admins may export CFL data
    if not is_platform_admin(user_identity, user_roles):
        if user_identity != "FJL":
            raise HTTPException(status_code=403, detail="Not Authorized")
    if tenant and tenant != "FJL":
        raise HTTPException(status_code=400, detail="Invalid tenant for CFL module")
    view_name = "vw_cfl_cpi_fjl_snapshot"

    # Sanitize filters
    file_date = sanitize_date(file_date, "file_date")
    operator = sanitize_filter(operator, "operator")

    # Same rule as the grid: never scan the whole table.
    if not file_date:
        file_date = _latest_date(db, view_name, "cap_date")

    where_clauses = []
    params = {}

    if file_date:
        where_clauses.append("cap_date = :file_date")
        params["file_date"] = file_date
    if operator:
        where_clauses.append("source = :operator")
        params["operator"] = operator

    where_str = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    data_sql = text(f"SELECT * FROM {view_name} {where_str} ORDER BY cap_date DESC, cap_time DESC, id DESC LIMIT 5000")
    rows = db.execute(data_sql, params).mappings().all()

    wb = Workbook()
    ws = wb.active
    ws.title = "Cruise Ferry CPI Export"

    # Headers
    headers = [
        "Capture Date", "Capture Time", "Trip Type", 
        "Operator/Source", "Origin Port", "Destination Port", 
        "Dep Date", "Dep Time", "Equipment", "Cabin Type",
        "Total Fare", "Pax Fare", "Veh Fare", "Cab Fare", "Taxes",
        "Num Pax", "Veh Size", "Currency", "Availability"
    ]
    ws.append(headers)

    # Data
    for r in rows:
        ws.append([
            r.cap_date.isoformat(), r.cap_time.isoformat(), r.trip_type,
            r.source, r.org, r.dest,
            r.out_dep_date.isoformat() if r.out_dep_date else "", 
            r.out_dep_time.isoformat() if r.out_dep_time else "",
            r.out_equip_name, r.out_cab_type,
            float(r.total_fare), float(r.out_per_pax_fare), float(r.out_veh_fare or 0), 
            float(r.out_cab_fare or 0), float(r.out_taxes),
            r.out_num_pax, r.veh_size, r.curr_code, r.out_avail
        ])

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"cruise_ferry_cpi_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ── Ferry Latest Prices — price points for the WinAir-family panel ─────
#
# FJL renders the airline tenants' Latest Prices panel, so these two
# endpoints speak /airline/price-points' contract: schemas/cfl_prices.py
# subclasses the airline models and routers/airline.py is untouched. They
# read ONLY vw_cfl_fjl_fares (migration 050) and differ from the airline pair
# on purpose:
#
#   * Markets are PORT NAMES ("Kristiansand-Hirtshals"), validated against
#     the ports the view actually holds; airline's station-code shape check
#     would reject every one of them.
#   * Every request is pinned to ONE currency. FJL fares are per-currency
#     ROWS, one per point of sale (the Norwegian site quotes NOK, the Danish
#     DKK, the German EUR), never FX-converted. A response mixing them would
#     plot 1,410 NOK beside 172 EUR on one axis, so currency is a filter
#     (defaulted, never absent) and the response echoes it instead of voting.
#   * No ref/comp pairing to undo: the view is one row per scraped fare, so
#     there is no UNION and no DISTINCT. One priced row is one point.
#   * No availability markers (owner decision D3): include_availability is
#     accepted so the shared panel can keep sending it, and is ignored.

FJL_FARES_VIEW = "vw_cfl_fjl_fares"

# Point-of-sale currencies in the order the UI offers them. NOK is the
# default: the Norwegian site is Fjord Line's home market.
FJL_CURRENCIES = ("NOK", "DKK", "EUR")
DEFAULT_FJL_CURRENCY = "NOK"

# The view normalises the feed's trip types to exactly these.
FJL_TRIP_TYPES = ("OW", "RT", "CRUISE")

# Same values and meaning as routers/airline.py: the ferry panel must cap
# and window exactly like the airline one. Copied rather than imported so a
# rename there can never stop this router importing (main.py imports every
# router at boot); test_cfl_price_points.py pins them to airline's values.
MAX_PRICE_POINTS = 20000
MAX_ROUTES_PER_REQUEST = 20
_HISTORY_WINDOW_DAYS = 180
# airline.py's per-market floor in `max(1000, MAX_PRICE_POINTS // n)`, named
# so a test can shrink it.
_MIN_PER_ROUTE_POINTS = 1000

# Ports change only when a new route starts being scraped.
_PORTS_TTL = 300.0
# Bounds a port name before it is looked up or echoed in an error. org/dest
# are varchar(32); 64 is sanitize_filter's limit.
_PORT_MAX_LEN = 64

_DAYS_LEFT_RE = re.compile(r"^[0-9]{1,4}$")
_CLOCK_RE = re.compile(r"^([01][0-9]|2[0-3]):?([0-5][0-9])$")


def _require_fjl(user_identity: str, user_roles: list[str], tenant: str | None) -> None:
    """The cfl module's access rule, exactly as /snapshots and /export inline it.

    FJL users, plus platform admins (who may name tenant=FJL). Any other
    identity is 403; any other ?tenant= is 400.
    """
    if not is_platform_admin(user_identity, user_roles):
        if user_identity != "FJL":
            raise HTTPException(status_code=403, detail="Not Authorized")
    if tenant and tenant != "FJL":
        raise HTTPException(status_code=400, detail="Invalid tenant for CFL module")


def _parse_currency(value: str | None) -> str:
    """NOK / DKK / EUR, case-insensitive; blank means the default (NOK)."""
    if value is None or not value.strip():
        return DEFAULT_FJL_CURRENCY
    cur = value.strip().upper()
    if cur not in FJL_CURRENCIES:
        raise HTTPException(
            status_code=400,
            detail=f"currency must be one of {', '.join(FJL_CURRENCIES)}",
        )
    return cur


def _parse_trip_type(value: str | None) -> str | None:
    """OW / RT / CRUISE, case-insensitive; blank means unscoped."""
    if value is None or not value.strip():
        return None
    trip = value.strip().upper()
    if trip not in FJL_TRIP_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"trip_type must be one of {', '.join(FJL_TRIP_TYPES)}",
        )
    return trip


def _parse_trip_types(value: str | None) -> list[str]:
    """CSV of OW / RT / CRUISE, each as _parse_trip_type; blank means unscoped."""
    trips: list[str] = []
    for part in (value or "").split(","):
        trip = _parse_trip_type(part)
        if trip and trip not in trips:
            trips.append(trip)
    return trips


def _parse_date(value: str | None, field_name: str) -> str | None:
    """sanitize_date plus a calendar check; returns the ASCII ISO date.

    The shape check alone lets 2026-02-30 through to Postgres, which then
    fails the request with a 500 instead of a 400. So do non-ASCII digits
    (a year written in Arabic-Indic digits, say): sanitize_date's regex and
    strptime both accept them, Postgres's date parser does not.
    """
    value = sanitize_date(value, field_name)
    if value is None:
        return None
    try:
        if not value.isascii():
            raise ValueError(value)
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Filter '{field_name}' is not a valid date")


def _parse_days_left(value: str | None) -> list[int]:
    """CSV of whole days before departure, e.g. "0,7,14"; duplicates collapse."""
    days: list[int] = []
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not _DAYS_LEFT_RE.match(part):
            raise HTTPException(
                status_code=400,
                detail="days_left must be comma-separated whole numbers, e.g. 0,7,14",
            )
        day = int(part)
        if day not in days:
            days.append(day)
    return days


def _parse_dep_time(value: str | None) -> str | None:
    """'HH:MM' ('HHMM' also accepted), normalised to the view's 'HH24:MI' text."""
    if value is None or not value.strip():
        return None
    match = _CLOCK_RE.match(value.strip())
    if not match:
        raise HTTPException(status_code=400, detail="dep_time must be HH:MM, e.g. 08:00")
    return f"{match.group(1)}:{match.group(2)}"


def _fjl_ports(db: Session) -> tuple[frozenset[str], dict[str, str | None]]:
    """Every FJL port name, plus a lower-case -> stored-spelling lookup.

    A port is any origin or destination in the view. DISTINCT over the
    (org, dest) PAIR rather than a UNION of the two columns: the pair streams
    off ix_cfl_snap_fjl_history's leading columns with no sort (~60ms over
    580k rows on dev), the UNION sorted 1.1M names through a temp file
    (~350ms). A lower-case form shared by two spellings maps to None, so
    only the exact spelling is accepted for those.
    """
    def _produce() -> tuple[frozenset[str], dict[str, str | None]]:
        rows = db.execute(text(f"SELECT DISTINCT org, dest FROM {FJL_FARES_VIEW}")).all()
        names = sorted({name for row in rows for name in row if name})
        by_lower: dict[str, str | None] = {}
        for name in names:
            key = name.lower()
            by_lower[key] = None if key in by_lower else name
        return frozenset(names), by_lower

    return cached(("cfl_fjl_ports", FJL_FARES_VIEW), _PORTS_TTL, _produce)


def _parse_fjl_routes(
    db: Session, routes: str | None, origin: str | None, destination: str | None
) -> list[tuple[str, str]]:
    """Requested markets as (origin, destination) port-name pairs.

    The two forms airline's _parse_routes takes (`routes=A-B,C-D`, or one
    origin/destination pair), but the halves are port names split on the
    single '-', and each must be a port the view holds, else 400. Matching
    is exact, then case-insensitive; the STORED spelling is what gets queried
    and echoed, so `market` on the points equals the label in `routes`.
    Duplicates collapse and order is preserved, as on the airline side.
    """
    raw: list[tuple[str, str]] = []
    for part in (routes or "").split(","):
        part = part.strip()
        if not part:
            continue
        halves = [half.strip() for half in part.split("-")]
        if len(halves) != 2 or not all(halves) or any(len(h) > _PORT_MAX_LEN for h in halves):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid route {part[:2 * _PORT_MAX_LEN + 1]!r}; expected "
                    "ORIGIN-DESTINATION port names, e.g. Kristiansand-Hirtshals"
                ),
            )
        raw.append((halves[0], halves[1]))

    if not raw:
        org = (origin or "").strip()
        dst = (destination or "").strip()
        if org and dst:
            raw.append((org, dst))

    if not raw:
        return []

    names, by_lower = _fjl_ports(db)

    def _canonical(name: str) -> str:
        if name in names:
            return name
        hit = by_lower.get(name.lower()) if len(name) <= _PORT_MAX_LEN else None
        if hit is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown port {name[:_PORT_MAX_LEN]!r}; not an FJL origin or destination",
            )
        return hit

    pairs: list[tuple[str, str]] = []
    for org, dst in raw:
        pair = (_canonical(org), _canonical(dst))
        if pair not in pairs:
            pairs.append(pair)
    return pairs


# One SELECT, no UNION: each view row is already one operator's fare for one
# sailing on one capture. Aliases are PricePointOut's names, so the panel
# reads a ferry point through its airline code path; the ferry-only fields
# follow. Careful with `market`: the VIEW's market column is the point of
# sale (NO/DK/DE) and leaves as pos_market, while the `market` produced here
# is the route key, built exactly like the labels in `routes`. The window
# partitions on that same expression and orders exactly as airline's
# row_order (dep_date, dep_time NULLS LAST, airline, tot_fare); trip_type,
# cap_time and id only break ties, so the cut at the cap is deterministic.
_CFL_PRICE_POINT_SQL = """
    SELECT
        org || '-' || dest                  AS market,
        operator                            AS airline,
        role,
        org                                 AS origin,
        dest                                AS destination,
        travel_date                         AS dep_date,
        dep_time,
        arr_time,
        duration_min,
        trip_type,
        cabin_type                          AS cab_code,
        cabin_desc                          AS cab_name,
        product                             AS ff_code,
        ship                                AS equip_code,
        seats,
        currency                            AS curr,
        fare - COALESCE(taxes, 0)           AS base_fare,
        COALESCE(taxes, 0)                  AS tax,
        fare                                AS tot_fare,
        cap_date,
        cap_time,
        days_left                           AS dbd,
        ship,
        product,
        pax_fare,
        veh_fare,
        cab_fare,
        num_pax,
        veh_size,
        cabin_desc,
        market                              AS pos_market,
        ROW_NUMBER() OVER (
            PARTITION BY org || '-' || dest
            ORDER BY travel_date, dep_time NULLS LAST, operator, fare,
                     trip_type, cap_time, id
        )                                   AS rn
    FROM {view}
    WHERE {where}
"""

# Projected explicitly so the window's `rn` cannot leak into the model.
_CFL_PRICE_POINT_COLUMNS = (
    "market, airline, role, origin, destination, dep_date, dep_time, arr_time, "
    "duration_min, trip_type, cab_code, cab_name, ff_code, equip_code, seats, "
    "curr, base_fare, tax, tot_fare, cap_date, cap_time, dbd, ship, product, "
    "pax_fare, veh_fare, cab_fare, num_pax, veh_size, cabin_desc, pos_market"
)


@router.get("/price-points", response_model=CflPricePointsResponse)
def list_cfl_price_points(
    db: Session = Depends(get_tenant_db),
    user_roles: list[str] = Depends(get_user_roles),
    user_identity: str = Depends(get_user_identity),
    tenant: str | None = Query(None),
    routes: str | None = Query(
        None,
        description="Comma-separated ORIGIN-DESTINATION port names, e.g. Kristiansand-Hirtshals.",
    ),
    origin: str | None = Query(None, description="Single-route form: origin port, e.g. Kristiansand."),
    destination: str | None = Query(None, description="Single-route form: destination port, e.g. Hirtshals."),
    currency: str | None = Query(
        DEFAULT_FJL_CURRENCY, description="Point-of-sale currency: NOK (default), DKK or EUR."
    ),
    cap_date: str | None = Query(None, description="Capture date; defaults to the newest."),
    cap_date_from: str | None = Query(
        None,
        description=(
            "Window start (inclusive), with cap_date_to and no cap_date: the capture "
            "plotted is the newest one inside the window that has fares for this query."
        ),
    ),
    cap_date_to: str | None = Query(None, description="Window end (inclusive); see cap_date_from."),
    airlines: str | None = Query(
        None, description="Comma-separated operator names, e.g. Fjord Line,Color Line."
    ),
    dep_from: str | None = Query(None),
    dep_to: str | None = Query(None),
    trip_type: str | None = Query(
        None, description="OW, RT or CRUISE; comma-separated for several, e.g. OW,RT."
    ),
    days_left: str | None = Query(
        None, description="Comma-separated days before departure, e.g. 0,7,14."
    ),
    include_availability: bool = Query(
        False,
        description="Accepted for parity with /airline/price-points; ferry responses carry no availability markers.",
    ),
):
    """Every priced fare on the requested routes, each from one capture, in one currency.

    With cap_date, every route is read on that capture; with no date at all,
    on the newest capture of all. With a cap_date_from / cap_date_to window
    instead, EACH route is read on the newest capture inside the window that
    has a fare for it passing every other filter here: route_cap_dates names
    each route's day and cap_date is the newest of them. That is what a date
    range means for FJL - most routes are captured only on Mondays, so the
    window's newest day overall usually has nothing for them - while every
    route is still drawn from one capture, as a single day would be.
    """
    _require_fjl(user_identity, user_roles, tenant)

    currency = _parse_currency(currency)
    market_pairs = _parse_fjl_routes(db, routes, origin, destination)
    if not market_pairs:
        raise HTTPException(
            status_code=400,
            detail="At least one route is required (routes=ORIGIN-DESTINATION or origin= and destination=)",
        )
    if len(market_pairs) > MAX_ROUTES_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=f"At most {MAX_ROUTES_PER_REQUEST} routes per request",
        )
    cap_date = _parse_date(cap_date, "cap_date")
    cap_date_from = _parse_date(cap_date_from, "cap_date_from")
    cap_date_to = _parse_date(cap_date_to, "cap_date_to")
    if (cap_date_from is None) != (cap_date_to is None):
        raise HTTPException(
            status_code=400, detail="cap_date_from and cap_date_to must be given together"
        )
    if cap_date_from and cap_date_from > cap_date_to:
        raise HTTPException(
            status_code=400, detail="cap_date_from must be on or before cap_date_to"
        )
    dep_from = _parse_date(dep_from, "dep_from")
    dep_to = _parse_date(dep_to, "dep_to")
    trip_types = _parse_trip_types(trip_type)
    days_left_list = _parse_days_left(days_left)
    operator_list = [
        name for name in
        (sanitize_filter(part.strip(), "airlines") for part in (airlines or "").split(",") if part.strip())
        if name
    ]

    route_labels = [f"{org}-{dst}" for org, dst in market_pairs]

    params: dict = {"currency": currency}
    for i, (org, dst) in enumerate(market_pairs):
        params[f"org{i}"] = org
        params[f"dst{i}"] = dst

    def routes_in(idx: list[int]) -> str:
        # Row-constructor IN list, one bound pair per market, as on the airline
        # side: plain equality on (org, dest) keeps ix_cfl_snap_fjl_history usable.
        return f"(org, dest) IN ({', '.join(f'(:org{i}, :dst{i})' for i in idx)})"

    # What every point needs: priced rows only (fare is NULLIF(total_fare, 0)
    # in the view, so this drops closed ('C') and unpriced rows alike), in the
    # requested currency. `optional` is the caller's narrowing.
    base = ["fare IS NOT NULL", "currency = :currency"]
    optional: list[str] = []
    if operator_list:
        params["airlines"] = operator_list
        optional.append("operator = ANY(:airlines)")
    if dep_from:
        params["dep_from"] = dep_from
        optional.append("travel_date >= :dep_from")
    if dep_to:
        params["dep_to"] = dep_to
        optional.append("travel_date <= :dep_to")
    if trip_types:
        params["trip_types"] = trip_types
        optional.append("trip_type = ANY(:trip_types)")
    if days_left_list:
        params["days_left"] = days_left_list
        optional.append("days_left = ANY(:days_left)")

    # Cap PER MARKET with the airline formula and its +1 sentinel; see the
    # rationale in airline.py's list_price_points.
    per_route_limit = max(_MIN_PER_ROUTE_POINTS, MAX_PRICE_POINTS // len(market_pairs))
    params["per_route_limit"] = per_route_limit + 1

    def points_on(day: str, idx: list[int]):
        """Routes `idx` on capture `day`: every filter, per-market capped."""
        inner = _CFL_PRICE_POINT_SQL.format(
            view=FJL_FARES_VIEW,
            where=" AND ".join(["cap_date = :cap_date", routes_in(idx), *base, *optional]),
        )
        sql = text(
            f"SELECT {_CFL_PRICE_POINT_COLUMNS} FROM ({inner}) q "
            "WHERE rn <= :per_route_limit ORDER BY market, rn"
        )
        return db.execute(sql, {**params, "cap_date": day}).mappings().all()

    def newest_day(i: int, narrowed: bool, below: str | None = None) -> str | None:
        """Newest capture in the window (or before `below`) with a fare for route i."""
        where = [routes_in([i]), *base, *(optional if narrowed else [])]
        bounds = "cap_date >= :cap_from AND " + ("cap_date < :below" if below else "cap_date <= :cap_to")
        found = db.execute(
            text(f"SELECT MAX(cap_date) FROM {FJL_FARES_VIEW} WHERE {bounds} AND {' AND '.join(where)}"),
            {**params, "cap_from": cap_date_from, "cap_to": cap_date_to, "below": below},
        ).scalar()
        return found.isoformat() if found is not None else None

    window = not cap_date and cap_date_from is not None
    route_days: dict[str, str] = {}
    if window:
        # Window form (see the docstring). Each route is resolved on its own -
        # a Monday-only route and a daily one share no newest day - and each is
        # still drawn from ONE capture, so every query keeps a cap_date
        # equality. Picked without the optional filters first: with them in the
        # MAX, the planner (no statistics for the view's computed currency /
        # trip_type / operator) gives up the index scan that stops at the first
        # hit and sums the whole window - 2 s on prod for 30 days with a trip
        # type, against under 20 ms without. Only a route the optional filters
        # leave empty on that day is searched again, with them, before it.
        picks: dict[int, str] = {}
        for i in range(len(market_pairs)):
            day = newest_day(i, narrowed=False)
            if day is not None:
                picks[i] = day
        rows = []
        for day in sorted(set(picks.values()), reverse=True):
            rows.extend(points_on(day, [i for i, d in picks.items() if d == day]))
        if optional:
            served = {row["market"] for row in rows}
            retry: dict[int, str] = {}
            for i, day in picks.items():
                if route_labels[i] not in served:
                    earlier = newest_day(i, narrowed=True, below=day)
                    if earlier is not None:
                        retry[i] = earlier
            for day in sorted(set(retry.values()), reverse=True):
                rows.extend(points_on(day, [i for i, d in retry.items() if d == day]))
        # Each market came from exactly one query, already in rn order; a
        # stable sort restores the single-query ordering (market, rn).
        rows.sort(key=lambda row: row["market"])
        for row in rows:
            route_days[row["market"]] = row["cap_date"].isoformat()
        cap_date = max(route_days.values()) if route_days else None
    else:
        # Same rule as the grid and the airline endpoint: never query without
        # a cap_date equality; pin the newest capture when the caller omits one.
        if not cap_date:
            cap_date = _latest_date(db, FJL_FARES_VIEW, "cap_date")
            if cap_date is None:
                return CflPricePointsResponse(
                    cap_date=None, routes=route_labels, currency=currency, points=[]
                )
        rows = points_on(cap_date, list(range(len(market_pairs))))

    # Any market that produced the sentinel row had more fares than we drew.
    per_market: dict[str, int] = {}
    for row in rows:
        per_market[row["market"]] = per_market.get(row["market"], 0) + 1
    truncated_routes = sorted(m for m, n in per_market.items() if n > per_route_limit)
    kept: dict[str, int] = {}
    points: list[CflPricePointOut] = []
    for row in rows:
        seen = kept.get(row["market"], 0)
        if seen >= per_route_limit:
            continue
        kept[row["market"]] = seen + 1
        # yq/yr are airline tax components with no ferry counterpart.
        points.append(CflPricePointOut(**row, yq=0, yr=0))

    return CflPricePointsResponse(
        cap_date=cap_date,
        routes=route_labels,
        currency=currency,
        truncated=bool(truncated_routes),
        truncated_routes=truncated_routes,
        points=points,
        no_fare_days=[],
        availability_suppressed=False,
        route_cap_dates=route_days,
    )


@router.get("/price-points/history", response_model=PriceHistoryResponse)
def cfl_price_point_history(
    db: Session = Depends(get_tenant_db),
    user_roles: list[str] = Depends(get_user_roles),
    user_identity: str = Depends(get_user_identity),
    tenant: str | None = Query(None),
    origin: str = Query(..., description="Origin port, e.g. Kristiansand."),
    destination: str = Query(..., description="Destination port, e.g. Hirtshals."),
    airline: str = Query(..., description="Operator, e.g. Color Line."),
    dep_date: str = Query(...),
    dep_time: str | None = Query(None, description="HH:MM; pins one sailing of the day."),
    trip_type: str | None = Query(None, description="OW, RT or CRUISE."),
    currency: str | None = Query(
        DEFAULT_FJL_CURRENCY, description="Point-of-sale currency: NOK (default), DKK or EUR."
    ),
):
    """How one sailing's fare moved across capture dates, in one currency.

    A sailing is route + operator + dep_date, narrowed by dep_time (an
    operator runs several crossings a day) and trip_type, and always pinned
    to one currency: each point of sale quotes the same sailing in its own
    currency, so an unpinned series would zigzag between NOK and EUR.
    """
    _require_fjl(user_identity, user_roles, tenant)

    currency = _parse_currency(currency)
    operator = sanitize_filter(airline, "airline")
    dep_date = _parse_date(dep_date, "dep_date")
    dep_time = _parse_dep_time(dep_time)
    trip_type = _parse_trip_type(trip_type)
    if not ((origin or "").strip() and (destination or "").strip() and operator and dep_date):
        raise HTTPException(
            status_code=400,
            detail="origin, destination, airline and dep_date are required",
        )
    # Both halves are non-blank here, so this is exactly one validated pair.
    [(org, dst)] = _parse_fjl_routes(db, None, origin, destination)

    params: dict = {
        "org": org,
        "dst": dst,
        "operator": operator,
        "dep_date": dep_date,
        "currency": currency,
        "window": _HISTORY_WINDOW_DAYS,
    }
    clauses = [
        "org = :org",
        "dest = :dst",
        "operator = :operator",
        "travel_date = :dep_date",
        "currency = :currency",
        "fare IS NOT NULL",
        # airline.py's capture window, written the same way: CAST(), not
        # `::date`, because text() reads that colon as a bind parameter.
        "cap_date >= CAST(:dep_date AS date) - CAST(:window AS integer) * INTERVAL '1 day'",
    ]
    if dep_time:
        params["dep_time"] = dep_time
        clauses.append("dep_time = :dep_time")
    if trip_type:
        params["trip_type"] = trip_type
        clauses.append("trip_type = :trip_type")

    # No DISTINCT, unlike airline's history: there is no per-competitor copy
    # to collapse here, and it could merge two sailings that happened to
    # share a capture time and a fare when dep_time is not given.
    sql = text(
        f"SELECT cap_date, cap_time, fare AS tot_fare, seats FROM {FJL_FARES_VIEW} "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY cap_date, cap_time, dep_time, trip_type, fare"
    )
    rows = db.execute(sql, params).mappings().all()

    dep_date_obj = datetime.strptime(dep_date, "%Y-%m-%d").date()
    return PriceHistoryResponse(
        airline=operator,
        flt_num=None,
        trip_type=trip_type,
        origin=org,
        destination=dst,
        dep_date=dep_date_obj,
        # The requested currency, always: every point was filtered to it.
        curr=currency,
        points=[
            PriceHistoryPointOut(
                cap_date=r["cap_date"],
                cap_time=r["cap_time"],
                tot_fare=r["tot_fare"],
                seats=r["seats"],
                dbd=(dep_date_obj - r["cap_date"]).days,
            )
            for r in rows
        ],
    )

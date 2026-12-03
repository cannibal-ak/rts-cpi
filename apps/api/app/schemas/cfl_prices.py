"""Ferry price points — FJL's twin of the airline Latest Prices schemas.

FJL (Fjord Line) renders the same Latest Prices panel as the WinAir-family
airline tenants, so its points ARE airline price points: every field the
panel already reads keeps its name and meaning. The ferry-only detail rides
on top as optional fields of a subclass, which keeps PricePointOut and
PricePointsResponse in schemas/airline.py — and therefore every airline
response — exactly as they were. Nothing here is imported by the airline
router.

How the airline fields are filled for a sailing (routers/cfl.py):

    market      "ORG-DST" from port names, e.g. "Kristiansand-Hirtshals"
    airline     the operator ("Fjord Line", "Color Line", ...)
    role        'reference' for Fjord Line, 'competitor' otherwise
    flt_num / stops / via / bkg_class      always None (no ferry meaning)
    cab_code / cab_name                    cabin type / cabin description
    ff_code     the product family (EC, ESTD, ...)
    equip_code  the ship
    duration_min  from the view, NOT re-derived from the clocks: overnight
                  sailings and cruises run past 24h, which the airline
                  clock-difference formula would wrap
    curr        the point-of-sale currency, always the one requested
    base_fare / tax / yq / yr / tot_fare   fare - taxes / taxes / 0 / 0 / fare
"""

from datetime import date
from typing import Optional

from app.schemas.airline import PricePointOut, PricePointsResponse


class CflPricePointOut(PricePointOut):
    """One operator's fare for one sailing, as observed on one capture."""

    # Ferry detail the airline fields cannot carry. All optional: a feed row
    # may leave any of them blank, and a consumer that only knows the airline
    # shape can ignore every one of them.
    ship: Optional[str] = None
    product: Optional[str] = None
    # The fare split — passenger, vehicle and cabin components of tot_fare,
    # in the same currency.
    pax_fare: Optional[float] = None
    veh_fare: Optional[float] = None
    cab_fare: Optional[float] = None
    num_pax: Optional[int] = None
    veh_size: Optional[str] = None
    cabin_desc: Optional[str] = None
    # Point of sale the fare was quoted on: 'NO' / 'DK' / 'DE' (the
    # Norwegian, Danish or German website). Named pos_market because
    # `market` is already the route key above.
    pos_market: Optional[str] = None


class CflPricePointsResponse(PricePointsResponse):
    """PricePointsResponse with ferry points and a single, requested currency.

    `currency` is always the currency the caller asked for (NOK by default),
    never a vote over the points: every point is filtered to it, because FJL
    fares are per-currency rows that must never share an axis. `no_fare_days`
    is always empty and `availability_suppressed` always False — the owner
    dropped the sold-out / not-on-sale markers for ferries.
    """

    # Narrowed to the subclass so serialisation keeps the ferry fields: a
    # list declared as PricePointOut would be dumped as PricePointOut and
    # silently drop them.
    points: list[CflPricePointOut] = []
    # Window requests only (cap_date_from / cap_date_to): the capture each
    # route was drawn from, "ORG-DST" -> day, for the routes that returned
    # points. Routes are resolved independently, so one response can mix
    # days; cap_date is then the newest of them. Empty for a single day.
    route_cap_dates: dict[str, date] = {}

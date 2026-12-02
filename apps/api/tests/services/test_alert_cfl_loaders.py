"""Ferry (FJL) alert loaders against the real vw_cfl_fjl_fares view.

Fixture rows go into cfl_cpi_snapshot as tenant FJL on cap_dates 1999-01-01 /
1999-01-02 with FAKE port names ("Testport A/B/C"), inside the db_session
transaction that is rolled back at test end — nothing is left behind and no
real capture is touched (every loader pins cap_date).

Covers:
  * route-market keys "<org>-<dest> (<CUR>)", one currency per key, the
    three points of sale (NO/DK/DE) kept apart;
  * own = Fjord Line (role 'reference'), competitor_count from the competitor
    set, closed / unpriced rows excluded from fares, cruises (org = dest)
    excluded, competitor-only crossings kept as competitor fares only;
  * service days: scheduled = any own row incl. closed, on_sale = own priced,
    a day only a competitor lists = unscheduled, stops always None;
  * the real handlers on those aggregates (dry run): ferry wording, ranks and
    keys stay inside one currency.

Run (throwaway copy inside cpi-api-1):
    pytest tests/services/test_alert_cfl_loaders.py -q
"""
from datetime import date

import pytest
from sqlalchemy import text

from app.services.alerts import evaluator, queries as q
from app.services.alerts.evaluator import EvalSummary, LoadedRule
from app.services.alerts.presets import PRESETS

FJL_TENANT = "cc000000-0000-0000-0000-000000000001"
CAP, PREV = date(1999, 1, 2), date(1999, 1, 1)
A, B, C = "Testport A", "Testport B", "Testport C"
AB = {cur: f"{A}-{B} ({cur})" for cur in ("NOK", "DKK", "EUR")}
CB_NOK = f"{C}-{B} (NOK)"

_SRC = {
    ("Fjord Line", "NO"): "https://www.fjordline.com/nb",
    ("Fjord Line", "DK"): "https://www.fjordline.com/dk",
    ("Fjord Line", "DE"): "https://www.fjordline.com/de",
    ("Color Line", "NO"): "https://www.colorline.no/",
    ("Color Line", "DK"): "https://www.colorline.dk/",
    ("Color Line", "DE"): "https://www.colorline.de/",
}
_CUR = {"NO": "NOK", "DK": "DKK", "DE": "EUR"}

# (cap, org, dest, operator, market, travel day, total_fare, avail, trip)
ROWS = [
    # current capture — head to head on A->B in all three points of sale
    (CAP, A, B, "Fjord Line", "NO", "1999-01-03", 1000, "A", "OW"),
    (CAP, A, B, "Fjord Line", "DK", "1999-01-03", 700, "A", "OW"),
    (CAP, A, B, "Fjord Line", "DE", "1999-01-03", 90, "A", "OW"),
    (CAP, A, B, "Color Line", "NO", "1999-01-03", 950, "A", "OW"),
    (CAP, A, B, "Color Line", "DK", "1999-01-03", 750, "A", "OW"),
    (CAP, A, B, "Color Line", "DE", "1999-01-03", 95, "A", "OW"),
    # 01-04: our sailing is listed but CLOSED; Color Line sells
    (CAP, A, B, "Fjord Line", "NO", "1999-01-04", 0, "C", "OW"),
    (CAP, A, B, "Color Line", "NO", "1999-01-04", 960, "A", "OW"),
    # 01-05: only Color Line lists a sailing
    (CAP, A, B, "Color Line", "NO", "1999-01-05", 970, "A", "OW"),
    # a cruise (org = dest) — never part of any key
    (CAP, A, A, "Fjord Line", "NO", "1999-01-03", 5000, "A", "CRUISE"),
    # a crossing we do not sail
    (CAP, C, B, "Color Line", "NO", "1999-01-03", 800, "A", "OW"),
    # 18 days out (15-30): ours only
    (CAP, A, B, "Fjord Line", "NO", "1999-01-20", 1100, "A", "OW"),
    # previous capture
    (PREV, A, B, "Fjord Line", "NO", "1999-01-03", 1000, "A", "OW"),
    (PREV, A, B, "Color Line", "NO", "1999-01-03", 1200, "A", "OW"),
    (PREV, A, B, "Fjord Line", "DK", "1999-01-03", 700, "A", "OW"),
    (PREV, A, B, "Color Line", "DK", "1999-01-03", 750, "A", "OW"),
]


@pytest.fixture
def fjl_rows(db_session):
    if db_session.execute(text("SELECT 1 FROM tenant WHERE id = CAST(:t AS uuid)"),
                          {"t": FJL_TENANT}).scalar() is None:
        pytest.skip("FJL tenant not present in DB")
    clash = db_session.execute(text(
        "SELECT count(*) FROM cfl_cpi_snapshot WHERE tenant_code = 'FJL' "
        "AND cap_date IN ('1999-01-01', '1999-01-02')")).scalar()
    assert clash == 0, "fixture dates must be free"
    for cap, org, dest, op, mkt, day, fare, avail, trip in ROWS:
        db_session.execute(text("""
            INSERT INTO cfl_cpi_snapshot (
                tenant_id, tenant_code, cap_date, cap_time, trip_type, source,
                org, dest, out_dep_date, out_dep_time, out_arr_time,
                total_fare, curr_code, out_avail
            ) VALUES (
                CAST(:tid AS uuid), 'FJL', :cap, '08:00', :trip, :src,
                :org, :dest, :day, '10:00', '13:15',
                :fare, :cc, :avail
            )
        """), {"tid": FJL_TENANT, "cap": cap, "trip": trip, "src": _SRC[(op, mkt)],
               "org": org, "dest": dest, "day": date.fromisoformat(day),
               "fare": fare, "cc": _CUR[mkt], "avail": avail})
    return db_session


def test_capture_keys_are_single_currency_route_markets(fjl_rows):
    agg = q.load_capture(fjl_rows, "FJL", CAP)

    assert set(agg.own) == {(AB["NOK"], "00-07"), (AB["DKK"], "00-07"),
                            (AB["EUR"], "00-07"), (AB["NOK"], "15-30")}
    own = agg.own[(AB["NOK"], "00-07")]
    # The closed 01-04 row carries no fare and must not drag the min to 0.
    assert (own.fare, own.currency, own.competitor_count) == (1000.0, "NOK", 1)
    assert (own.origin, own.destination) == (A, B)
    assert agg.own[(AB["DKK"], "00-07")].fare == 700.0
    assert agg.own[(AB["EUR"], "00-07")].fare == 90.0
    assert agg.own[(AB["NOK"], "15-30")].competitor_count == 0

    comp = agg.competitors[(AB["NOK"], "00-07", "Color Line")]
    assert (comp.fare, comp.currency, comp.observations) == (950.0, "NOK", 3)
    assert agg.competitors[(AB["EUR"], "00-07", "Color Line")].fare == 95.0
    # A crossing we do not sail keeps its competitor fare, gets no OwnFare.
    assert (CB_NOK, "00-07", "Color Line") in agg.competitors
    assert not any(k[0] == CB_NOK for k in agg.own)

    for (route, _w, _c), cf in agg.competitors.items():
        assert q.cfl_route_currency(route) == cf.currency
        assert cf.origin != cf.destination
    for (route, _w), of in agg.own.items():
        assert q.cfl_route_currency(route) == of.currency
    assert not any(A + "-" + A in k[0] for k in list(agg.own) + list(agg.competitors))


def test_service_days_scheduled_closed_and_unlisted(fjl_rows):
    svc = q.load_service_capture(fjl_rows, "FJL", CAP)
    cell = svc.cells[(AB["NOK"], "00-07", "OW")]
    assert (cell.origin, cell.destination, cell.trip_type) == (A, B, "OW")
    by_day = {d.dep_date.isoformat(): d for d in cell.days}
    assert sorted(by_day) == ["1999-01-03", "1999-01-04", "1999-01-05"]

    sold = by_day["1999-01-03"]
    assert (sold.own_scheduled, sold.own_on_sale, sold.own_fare, sold.currency) == (
        True, True, 1000.0, "NOK")
    closed = by_day["1999-01-04"]
    assert (closed.own_scheduled, closed.own_on_sale, closed.own_fare) == (True, False, None)
    unlisted = by_day["1999-01-05"]
    assert (unlisted.own_scheduled, unlisted.own_on_sale) == (False, False)
    assert [(c.competitor, c.fare, c.currency) for c in unlisted.competitors] == [
        ("Color Line", 970.0, "NOK")]
    assert all(d.own_stops is None and not d.own_stops_complete for d in cell.days)
    assert all(c.stops is None for d in cell.days for c in d.competitors)

    # Other points of sale are separate cells, never merged into the NOK one.
    assert [d.dep_date.isoformat() for d in svc.cells[(AB["DKK"], "00-07", "OW")].days] == [
        "1999-01-03"]
    # No cell on a crossing we do not sail, and none for the cruise.
    assert not any(k[0] in (CB_NOK, f"{A}-{A} (NOK)") for k in svc.cells)


def _rule(key, **cond):
    p = PRESETS[key]
    return LoadedRule(id="00000000-0000-0000-0000-000000000000", rule_key=key,
                      preset_key=key, name=p.name, severity=p.severity_default,
                      condition=p.validate_condition({**p.defaults(), **cond}))


def _dry(db, key, rule, rule_keys=None):
    cur, prev = evaluator._load_pair(db, "FJL", CAP, PREV, rule_keys or [key])
    s = EvalSummary(tenant_code="FJL", cap_date=CAP, prev_cap_date=PREV, mode="preview")
    evaluator._DISPATCH[key](db, FJL_TENANT, rule, cur, prev, s, "preview", True)
    return s


def test_handlers_on_ferry_aggregates(fjl_rows):
    move = _dry(fjl_rows, "comp_price_move", _rule("comp_price_move"))
    assert [x["message"] for x in move.samples] == [
        "Color Line cut its Testport A-Testport B (NOK) fare 20.8% "
        "(NOK 1,200.00 → NOK 950.00) for sailings 00-07 days out."
    ]
    assert move.samples[0]["payload"]["source_kind"] == "cfl"

    pos = _dry(fjl_rows, "undercut_position", _rule("undercut_position"))
    assert [x["message"] for x in pos.samples] == [
        "We are no longer cheapest on Testport A-Testport B (NOK) for sailings "
        "00-07 days out - rank 2 of 2. Color Line at NOK 950.00 against our NOK 1,000.00."
    ]
    assert pos.samples[0]["payload"]["currency"] == "NOK"

    gap = _dry(fjl_rows, "service_gap",
               _rule("service_gap", min_gap_days=2, min_days_observed=3))
    assert [x["message"] for x in gap.samples] == [
        "We are not on sale on Testport A-Testport B (NOK) on 2 of 3 sailing days "
        "00-07 days out - 4 Jan, 5 Jan (1 with no sailing of ours, 1 with no fare). "
        "Color Line is selling from NOK 960.00."
    ]
    p = gap.samples[0]["payload"]
    assert (p["days_no_flight"], p["days_sold_out"], p["gap_dates"]) == (
        1, 1, ["1999-01-04", "1999-01-05"])

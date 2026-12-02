"""Alert message strings, payloads and source gating — airline pinned, FJL ferry.

No database: the handlers run on hand-built aggregates with dry_run=True (the
only exit, evaluator._emit, then just samples), and the edge-trigger ledger is
an in-memory dict.

Two jobs:
  * PIN the airline strings. Every expected airline message below is the exact
    text the templates produced before the ferry change, so any edit that
    alters an airline message fails here (the full-data proof is the parity
    capture in the build report; this keeps it from regressing later);
  * check the FJL wording ("sailings", "sailing days", "no sailing of ours"),
    the ferry payload marker, the price line's currency guard, and that
    stops_disadvantage never runs for a ferry tenant.

Run (throwaway copy inside cpi-api-1):
    pytest tests/services/test_alert_messages_fjl.py -q
"""
from datetime import date

import pytest

from app.services.alerts import evaluator, queries as q
from app.services.alerts.evaluator import EvalSummary, LoadedRule
from app.services.alerts.presets import (
    PRESETS, PRESET_ORDER, preset_description, preset_supported, tunables_payload,
)
from app.services.alerts.queries import (
    CaptureAggregate, CompetitorFare, OwnFare, ServiceAggregate, ServiceCell,
    ServiceCompetitorDay, ServiceDay,
)
from app.services.alerts.views import (
    ALERT_VIEW_MAP, SOURCE_AIRLINE, SOURCE_CFL, is_alertable, resolve_view,
    source_kind,
)
from app.routers.airline import AIRLINE_VIEW_MAP

CUR, PREV = date(1999, 1, 2), date(1999, 1, 1)
W = "00-07"

AIR = dict(code="DA", route="AAA-BBB", org="AAA", dst="BBB", comp="XX", cur="USD")
FJL = dict(code="FJL", route="Kristiansand-Hirtshals (NOK)", org="Kristiansand",
           dst="Hirtshals", comp="Color Line", cur="NOK")


@pytest.fixture
def ledger(monkeypatch):
    """In-memory edge-trigger ledger: scope_key -> last state."""
    state: dict[str, str] = {}
    monkeypatch.setattr(q, "last_emitted_state",
                        lambda db, tid, scope, before: state.get(scope))
    return state


def _rule(key, **cond):
    p = PRESETS[key]
    return LoadedRule(
        id="00000000-0000-0000-0000-000000000000", rule_key=key, preset_key=key,
        name=p.name, severity=p.severity_default,
        condition=p.validate_condition({**p.defaults(), **cond}))


def _agg(t, cap, comp_fare, own_fare, comp_cur=None, service=None):
    cur = comp_cur or t["cur"]
    comps = {}
    if comp_fare is not None:
        comps[(t["route"], W, t["comp"])] = CompetitorFare(
            t["route"], t["org"], t["dst"], W, t["comp"], comp_fare, cur, 5)
    own = {}
    if own_fare is not None:
        own[(t["route"], W)] = OwnFare(
            t["route"], t["org"], t["dst"], W, own_fare, t["cur"], 1)
    return CaptureAggregate(cap_date=cap, competitors=comps, own=own, service=service)


def _run(t, key, rule, cur, prev):
    s = EvalSummary(tenant_code=t["code"], cap_date=cur.cap_date,
                    prev_cap_date=prev.cap_date, mode="preview")
    evaluator._DISPATCH[key](None, "tid", rule, cur, prev, s, "preview", True)
    return s


def _messages(s):
    return [x["message"] for x in s.samples]


# ── views / presets ──────────────────────────────────────────

def test_alert_view_map_extends_airline_map_unchanged():
    for code, view in AIRLINE_VIEW_MAP.items():
        assert ALERT_VIEW_MAP[code] == view
        assert source_kind(code) == SOURCE_AIRLINE
    assert ALERT_VIEW_MAP["FJL"] == "vw_cfl_fjl_fares"
    assert "FJL" not in AIRLINE_VIEW_MAP, "the grid's whitelist must stay airline-only"
    assert set(ALERT_VIEW_MAP) == set(AIRLINE_VIEW_MAP) | {"FJL"}
    assert source_kind("fjl") == SOURCE_CFL and is_alertable("FJL")
    assert resolve_view(" fjl ") == "vw_cfl_fjl_fares"


def test_preset_support_by_source():
    for key in PRESET_ORDER:
        assert preset_supported(key, SOURCE_AIRLINE)
        assert preset_supported(key, SOURCE_CFL) is (key != "stops_disadvantage")


def test_airline_tunables_and_descriptions_unchanged():
    for key in PRESET_ORDER:
        p = PRESETS[key]
        expected = [
            {"key": t.key, "label": t.label, "type": t.type, "unit": t.unit,
             "min": t.min, "max": t.max, "step": t.step,
             "options": t.options, "help": t.help}
            for t in p.tunables
        ]
        assert tunables_payload(p) == expected
        assert tunables_payload(p, SOURCE_AIRLINE) == expected
        assert preset_description(p, SOURCE_AIRLINE) == p.description


def test_cfl_tunables_only_reword():
    for key in PRESET_ORDER:
        p = PRESETS[key]
        air, cfl = tunables_payload(p), tunables_payload(p, SOURCE_CFL)
        assert [t["key"] for t in air] == [t["key"] for t in cfl]
        for a, c in zip(air, cfl):
            for f in ("type", "min", "max", "step", "options"):
                assert a[f] == c[f], (key, a["key"], f)
    sg = {t["key"]: t for t in tunables_payload(PRESETS["service_gap"], SOURCE_CFL)}
    assert sg["include_sold_out"]["label"] == "Count days we sail but have no fare"
    assert sg["min_competitors"]["unit"] == "operators"
    for key in ("undercut_position", "comp_price_move", "comp_price_threshold", "service_gap"):
        text_ = preset_description(PRESETS[key], SOURCE_CFL).lower()
        assert "flight" not in text_ and "airline" not in text_


def test_route_market_label_round_trip():
    label = q.cfl_route_label("Kristiansand", "Hirtshals", "NOK")
    assert label == "Kristiansand-Hirtshals (NOK)"
    assert q.cfl_route_currency(label) == "NOK"
    assert q.cfl_route_currency("AAA-BBB") is None
    assert q.cfl_route_currency(None) is None


def test_cfl_bucket_sql_is_the_airline_ladder():
    assert q._CFL_BUCKET_SQL == q._BUCKET_SQL.replace("ref_dep_date", "travel_date")


# ── comp_price_move ──────────────────────────────────────────

def test_price_move_airline_message_pinned(ledger):
    s = _run(AIR, "comp_price_move", _rule("comp_price_move"),
             _agg(AIR, CUR, 150.0, None), _agg(AIR, PREV, 200.0, None))
    assert _messages(s) == [
        "XX cut its AAA-BBB fare 25.0% (USD 200.00 → USD 150.00) "
        "for departures 00-07 days out."
    ]
    payload = s.samples[0]["payload"]
    assert "source_kind" not in payload
    assert set(payload) == {
        "route", "origin", "destination", "competitor", "window", "metric",
        "currency", "prev_value", "current_value", "delta_abs", "delta_pct",
        "observations", "prev_observations", "direction"}


def test_price_move_fjl_message(ledger):
    s = _run(FJL, "comp_price_move", _rule("comp_price_move"),
             _agg(FJL, CUR, 950.0, None), _agg(FJL, PREV, 1200.0, None))
    assert _messages(s) == [
        "Color Line cut its Kristiansand-Hirtshals (NOK) fare 20.8% "
        "(NOK 1,200.00 → NOK 950.00) for sailings 00-07 days out."
    ]
    p = s.samples[0]["payload"]
    assert p["source_kind"] == "cfl"
    assert p["route"] == "Kristiansand-Hirtshals (NOK)" and p["currency"] == "NOK"


# ── undercut_position ────────────────────────────────────────

def test_position_airline_messages_pinned(ledger):
    rule = _rule("undercut_position")
    s = _run(AIR, "undercut_position", rule,
             _agg(AIR, CUR, 150.0, 160.0), _agg(AIR, PREV, 150.0, 160.0))
    assert _messages(s) == [
        "We are no longer cheapest on AAA-BBB for departures 00-07 days out - "
        "rank 2 of 2. XX at USD 150.00 against our USD 160.00."
    ]
    ledger["rank|AAA-BBB|00-07"] = "undercut"
    s = _run(AIR, "undercut_position", rule,
             _agg(AIR, CUR, 150.0, 140.0), _agg(AIR, PREV, 150.0, 160.0))
    assert _messages(s) == [
        "We are cheapest again on AAA-BBB for departures 00-07 days out at USD 140.00."
    ]


def test_position_fjl_messages(ledger):
    rule = _rule("undercut_position")
    s = _run(FJL, "undercut_position", rule,
             _agg(FJL, CUR, 950.0, 1000.0), _agg(FJL, PREV, 950.0, 1000.0))
    assert _messages(s) == [
        "We are no longer cheapest on Kristiansand-Hirtshals (NOK) for sailings "
        "00-07 days out - rank 2 of 2. Color Line at NOK 950.00 against our NOK 1,000.00."
    ]
    ledger["rank|Kristiansand-Hirtshals (NOK)|00-07"] = "undercut"
    s = _run(FJL, "undercut_position", rule,
             _agg(FJL, CUR, 950.0, 900.0), _agg(FJL, PREV, 950.0, 1000.0))
    assert _messages(s) == [
        "We are cheapest again on Kristiansand-Hirtshals (NOK) for sailings "
        "00-07 days out at NOK 900.00."
    ]


# ── comp_price_threshold ─────────────────────────────────────

def test_threshold_airline_message_pinned_and_currency_field_ignored(ledger):
    rule = _rule("comp_price_threshold", value=155.0, routes=["AAA-BBB"],
                 currency="EUR")       # airline rules have always ignored it
    s = _run(AIR, "comp_price_threshold", rule,
             _agg(AIR, CUR, 150.0, None), _agg(AIR, PREV, 160.0, None))
    assert _messages(s) == [
        "XX moved below USD 155.00 on AAA-BBB (USD 160.00 → USD 150.00) "
        "for departures 00-07 days out."
    ]
    assert s.groups_skipped_currency == 0


def test_threshold_fjl_message_and_currency_guard(ledger):
    route = FJL["route"]
    rule = _rule("comp_price_threshold", value=1000.0, routes=[route], currency="NOK")
    s = _run(FJL, "comp_price_threshold", rule,
             _agg(FJL, CUR, 950.0, None), _agg(FJL, PREV, 1100.0, None))
    assert _messages(s) == [
        "Color Line moved below NOK 1,000.00 on Kristiansand-Hirtshals (NOK) "
        "(NOK 1,100.00 → NOK 950.00) for sailings 00-07 days out."
    ]
    # A line stored in another currency is never compared with these fares.
    wrong = _rule("comp_price_threshold", value=1000.0, routes=[route], currency="EUR")
    s = _run(FJL, "comp_price_threshold", wrong,
             _agg(FJL, CUR, 950.0, None), _agg(FJL, PREV, 1100.0, None))
    assert s.samples == [] and s.groups_skipped_currency == 1


# ── service_gap ──────────────────────────────────────────────

def _svc_agg(t, days):
    """days: list of (iso_day, scheduled, on_sale) with one competitor selling."""
    cell_days = tuple(
        ServiceDay(
            dep_date=date.fromisoformat(d), own_scheduled=sch, own_on_sale=sale,
            own_stops=None, own_stops_complete=False,
            own_fare=100.0 if sale else None, currency=t["cur"] if sale else None,
            competitors=(ServiceCompetitorDay(t["comp"], None, 99.0, t["cur"]),),
        )
        for d, sch, sale in days
    )
    cell = ServiceCell(t["route"], t["org"], t["dst"], "OW", W, cell_days)
    return _agg(t, CUR, None, None,
                service=ServiceAggregate(CUR, {(t["route"], W, "OW"): cell}))


EIGHT = [f"1999-01-0{i}" for i in range(2, 10)]


def _gap_days(spec):
    """spec maps iso day -> 'none' | 'closed'; every other day is on sale."""
    return [(d, spec.get(d) != "none", d not in spec) for d in EIGHT]


def _sg(t, days, ledger_state=None, ledger=None, **cond):
    rule = _rule("service_gap", **cond)
    if ledger_state:
        ledger[f"svc|{t['route']}|OW|{W}"] = ledger_state
    cur = _svc_agg(t, days)
    return _messages(_run(t, "service_gap", rule, cur, _agg(t, PREV, None, None)))


def test_service_gap_airline_messages_pinned(ledger):
    mixed = _gap_days({"1999-01-03": "none", "1999-01-04": "none", "1999-01-05": "closed"})
    assert _sg(AIR, mixed) == [
        "We are not on sale on AAA-BBB on 3 of 8 departure days 00-07 days out - "
        "3 Jan, 4 Jan, 5 Jan (2 unscheduled, 1 with no fare). XX is selling from USD 99.00."
    ]
    none4 = [(d, False, False) for d in EIGHT[:4]]
    assert _sg(AIR, none4) == [
        "We have nothing on sale on AAA-BBB on any of the 4 departure days 00-07 "
        "days out (all unscheduled). XX is selling from USD 99.00."
    ]
    closed4 = [(d, True, False) for d in EIGHT[:4]]
    assert _sg(AIR, closed4) == [
        "We have nothing on sale on AAA-BBB on any of the 4 departure days 00-07 "
        "days out (all scheduled with no fare). XX is selling from USD 99.00."
    ]
    assert _sg(AIR, _gap_days({}), "gap", ledger) == [
        "We are back on sale on AAA-BBB on every one of the 8 departure days 00-07 days out."
    ]


def test_service_gap_fjl_messages(ledger):
    mixed = _gap_days({"1999-01-03": "none", "1999-01-04": "none", "1999-01-05": "closed"})
    assert _sg(FJL, mixed) == [
        "We are not on sale on Kristiansand-Hirtshals (NOK) on 3 of 8 sailing days "
        "00-07 days out - 3 Jan, 4 Jan, 5 Jan (2 with no sailing of ours, 1 with no "
        "fare). Color Line is selling from NOK 99.00."
    ]
    none4 = [(d, False, False) for d in EIGHT[:4]]
    assert _sg(FJL, none4) == [
        "We have nothing on sale on Kristiansand-Hirtshals (NOK) on any of the 4 "
        "sailing days 00-07 days out (no sailing of ours listed). Color Line is "
        "selling from NOK 99.00."
    ]
    closed4 = [(d, True, False) for d in EIGHT[:4]]
    assert _sg(FJL, closed4) == [
        "We have nothing on sale on Kristiansand-Hirtshals (NOK) on any of the 4 "
        "sailing days 00-07 days out (our sailings listed with no fare). Color Line "
        "is selling from NOK 99.00."
    ]
    assert _sg(FJL, _gap_days({}), "gap", ledger) == [
        "We are back on sale on Kristiansand-Hirtshals (NOK) on every one of the 8 "
        "sailing days 00-07 days out."
    ]


# ── stops_disadvantage: pinned for airlines, never run for FJL ──

def test_stops_airline_message_pinned(ledger):
    days = tuple(
        ServiceDay(dep_date=date.fromisoformat(d), own_scheduled=True,
                   own_on_sale=True, own_stops=1, own_stops_complete=True,
                   own_fare=150.0, currency="USD",
                   competitors=(ServiceCompetitorDay("XX", 0, 120.0, "USD"),))
        for d in EIGHT[:3]
    )
    cell = ServiceCell("AAA-BBB", "AAA", "BBB", "OW", W, days)
    cur = _agg(AIR, CUR, None, None,
               service=ServiceAggregate(CUR, {("AAA-BBB", W, "OW"): cell}))
    s = _run(AIR, "stops_disadvantage", _rule("stops_disadvantage"), cur,
             _agg(AIR, PREV, None, None))
    assert _messages(s) == [
        "XX flies AAA-BBB in nonstop against our 1 stop, on 3 of 3 departure days "
        "00-07 days out. XX at USD 120.00 against our USD 150.00."
    ]


def test_evaluate_pair_never_runs_stops_for_fjl(monkeypatch):
    rules = [_rule("stops_disadvantage"), _rule("comp_price_move")]
    monkeypatch.setattr(evaluator, "load_active_rules",
                        lambda db, tid, keys=None: list(rules))
    empty = ServiceAggregate(CUR, {})
    monkeypatch.setattr(q, "load_capture",
                        lambda db, code, cap: CaptureAggregate(cap, {}, {}))
    monkeypatch.setattr(q, "load_service_capture", lambda db, code, cap: empty)

    fjl = evaluator.evaluate_pair(None, "tid", "FJL", CUR, PREV, dry_run=True)
    assert fjl.rules_evaluated == ["comp_price_move"]
    air = evaluator.evaluate_pair(None, "tid", "DA", CUR, PREV, dry_run=True)
    assert air.rules_evaluated == ["stops_disadvantage", "comp_price_move"]


def test_preview_refuses_stops_for_fjl_before_touching_data():
    s = evaluator.preview_rule(
        None, "tid", "FJL", "stops_disadvantage", {},
        rule_id="00000000-0000-0000-0000-000000000000",
        rule_name="x", severity="warning")
    assert s.note == "stops_disadvantage is not available for this tenant"
    assert s.events_created == 0 and s.cap_date is None

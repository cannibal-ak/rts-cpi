#!/usr/bin/env python3
"""Provision Superset dashboard 10: Fjord Line (FJL) in WinAir's layout.

Spec: docs/fjl-winair-spec.md section 5 (owner decisions D1-D4, D6). The CPI
app's registry "3" points at the dashboard this creates. Dashboard 2 (FJL's
previous dashboard) and every one of its datasets and slices stay exactly as
they are, so pointing registry "3" back at dashboard 2 is a complete rollback.

WHAT IT CREATES (one transaction, INSERTs only)
-----------------------------------------------
  datasets   fjl_all_operators_fares      virtual, ~ WM ds32, over vw_cfl_fjl_fares
             fjl_pricing_recommendations  virtual, ~ WM ds33, ONE grouped pass
             ids = max(tables.id)+1.. ; database = the one ds32 uses. Columns
             come from Superset's own get_columns_description() -- the call
             behind "Sync columns from source" -- so types/is_dttm are exactly
             what Superset would store. A 'count' metric is cloned from ds32/33.
  slices     ids = max(slices.id)+1.. in PLAN order:
             10 canonical charts cloned from WinAir (109 minus its availability
             query B -> a plain line chart, 105, 106, 95, 100, 111, 102, 107,
             96, 112) on the two new datasets, fare format ',.0f' (never '$'),
             + 5 FJL-only "More" charts cloned from 62, 66, 65, 69, 70 on their
             ORIGINAL datasets 5 / 5 / 5 / 20 / 21.
  dashboard  max(dashboards.id)+1 (10 on dev): ROOT -> GRID -> TABS-fjlTopNav
             as the ONLY grid child (so the API reports tabs_are_navigation),
             each nav TAB nesting a sub-TABS of one ROW / one CHART per TAB,
             exactly dash 6's shape; 8 native filters with BOTH scope.excluded
             and a matching chartsInScope; dash 6's css with FJL markers and
             ink #D7002B; label_colors; published; owners/roles as dash 6.
  embedded   one embedded_dashboards row (allow_domain_list as dash 6's).

NOTHING EXISTING IS UPDATED OR DELETED -- enforced by SQLite, not convention.
Every write connection installs an authorizer that DENIES UPDATE and DELETE on
every table and INSERT outside an allowlist of the tables a new dashboard needs
(_Guard below). A stray UPDATE raises "not authorized" and the whole
transaction rolls back.

HOUSE PATTERN (parity_pw_rebuild.py)
------------------------------------
  --show      recon + plan preview; superset.db opened read-only.
  --dry-run   the ENTIRE plan against an in-memory COPY of superset.db
              (sqlite backup API), verified, then discarded.
  --backup    write a timestamped IST copy of superset.db and a JSON copy of
              dashboards 2 and 6 (rows, slices, datasets, embedded rows) to
              /app/superset_home/fjl_dash10_backups/; read-only on the DB.
              Copy them to ~/CPI/dashboard_meta_backups/ BEFORE --apply.
  --apply     refuses if the marker table or any target object exists; takes
              the same two backups again, then BEGIN IMMEDIATE: marker table
              _fjl_dash10_backup (created ids + a per-row sha256 of every
              pre-existing row in the protected tables), plan, verify, COMMIT.
  --verify    read-only: re-validates the created objects and proves every
              pre-existing protected row is byte-identical to the pre-apply
              digest stored in the marker table.
  --revert    a revert is a write too, so it first takes its own timestamped
              IST copy of superset.db (+ JSON of dashboards 2, 6 and the FJL
              dashboard). It REFUSES (nothing deleted) while any row it did
              not create references the created objects -- e.g. a chart added
              to the dashboard in the Superset UI -- because deleting only the
              recorded rows would leave that row dangling, and SQLite re-uses
              ids, so a later --apply would inherit it and fail verification.
              Otherwise it deletes exactly the rows recorded in the marker
              (authorizer: DELETE on those tables only, no UPDATE/INSERT),
              proves the rest is byte-identical, drops the marker. The .bak
              files stay as the nuclear option.
  --check-charts TOKEN_FILE [--currency NOK] [--cap-date 2026-05-22]
              every chart on the new dashboard through Superset's REST
              /api/v1/chart/data with a guest token READ FROM A FILE
              (X-GuestToken, form_data.dashboardId, force), plus a per-chart
              currency / cap_date census under the same token. Fails if any
              chart errors or any chart can see more than one currency. The
              token is never printed.

Run INSIDE cpi-superset-1, streaming the file from the checkout:

  ssh docker-host "docker exec -i cpi-superset-1 python3 - --show"    < scripts/superset/fjl_dash10_provision.py
  ssh docker-host "docker exec -i cpi-superset-1 python3 - --dry-run" < scripts/superset/fjl_dash10_provision.py
  ssh docker-host "docker exec -i cpi-superset-1 python3 - --backup"  < scripts/superset/fjl_dash10_provision.py
  ssh docker-host "docker exec -i cpi-superset-1 python3 - --apply"   < scripts/superset/fjl_dash10_provision.py
  ssh docker-host "docker exec -i cpi-superset-1 python3 - --verify"  < scripts/superset/fjl_dash10_provision.py
  ssh docker-host "docker exec -i cpi-superset-1 python3 - --revert"  < scripts/superset/fjl_dash10_provision.py

FOLLOW-UPS (not done here)
--------------------------
  * apps/api/app/routers/superset.py: DASHBOARDS["3"] -> the printed ids/uuids
    (prod mints its own uuids -- they will differ), TENANT_CAPDATE_ONLY_TABLES
    ["FJL"] += both dataset names, FJL currency RLS for both names.
  * infra/superset_config.py: _CPI_CRUISE_DASHBOARD_IDS = {2} drives the ship
    loader on /embedded/<uuid>; add the new dashboard id there or the FJL
    embed shows the airplane loader (cosmetic; needs a Superset restart).
  * Verify colours with an UNSCOPED guest token (the DreamAir Exp lesson):
    scripts/superset/verify_dashboard_colors.py <new dash id> <token>.
"""
import argparse
import copy
import datetime
import hashlib
import json
import os
import sqlite3
import sys
import uuid as uuidlib

DB = "/app/superset_home/superset.db"
BACKUP_DIR = "/app/superset_home/fjl_dash10_backups"
BACKUP_TABLE = "_fjl_dash10_backup"
SUPERSET = "http://localhost:8088"

SRC_DASH = 6            # WinAir, canonical -- read only
FJL_LEGACY_DASH = 2     # FJL's previous dashboard -- read only (rollback target)
DASH_TITLE = "Cruise/Ferry CPI FJL Dashboard"
DASH_SLUG = "cruise-ferry-cpi-fjl"

FARES = "fjl_all_operators_fares"
RECOS = "fjl_pricing_recommendations"
ARROW = "→"
EMDASH = "—"

# ---------------------------------------------------------------------------
# Datasets. FARES_SQL is the spec's text verbatim. RECOS_SQL is ONE grouped
# pass: cap_date and currency are GROUP BY keys and pass straight through the
# two projection levels, so the guest-token RLS clause Superset ANDs onto the
# OUTER query ("cap_date = ... AND currency = ...") is pushed by Postgres into
# the aggregate's WHERE -- one capture, one currency is all that is read.
# Price logic is WM ds33's verbatim (gap %, +/-5 status, 15/5/-5 actions);
# recommended_change has no _usd: it is in the row's own currency.
# ---------------------------------------------------------------------------
FARES_SQL = (
    "SELECT travel_date, operator AS airline, fare, route, org AS origin, "
    "dest AS destination, trip_type, cap_date, role, dtd_bucket, days_left, "
    "ship, dep_time, duration_min, currency, market, product, pax_fare, "
    "veh_fare, cab_fare, taxes FROM vw_cfl_fjl_fares WHERE fare IS NOT NULL"
)

RECOS_SQL = """SELECT route, ref_dep_date, travel_date, cap_date, trip_type, currency, origin, destination,
  ROUND(fjl_price::numeric, 2) AS fjl_price,
  ROUND(lowest_comp_price::numeric, 2) AS lowest_comp_price,
  lowest_competitor,
  price_gap_pct,
  CASE WHEN price_gap_pct > 5 THEN 'Overpriced' WHEN price_gap_pct < -5 THEN 'Underpriced' ELSE 'Aligned' END AS price_status,
  CASE WHEN price_gap_pct > 15 THEN 'Reduce' WHEN price_gap_pct > 5 THEN 'Monitor' WHEN price_gap_pct >= -5 THEN 'No Change' ELSE 'Consider Increase' END AS recommendation,
  ROUND((lowest_comp_price - fjl_price)::numeric, 2) AS recommended_change,
  days_left,
  CASE WHEN days_left <= 7 THEN '00-07' WHEN days_left <= 14 THEN '08-14' WHEN days_left <= 30 THEN '15-30' WHEN days_left <= 60 THEN '31-60' ELSE '60+' END AS dtd_bucket
FROM (
  SELECT g.*,
    CASE WHEN g.lowest_comp_price > 0 THEN ROUND(((g.fjl_price - g.lowest_comp_price)/g.lowest_comp_price*100)::numeric, 1) ELSE 0 END AS price_gap_pct
  FROM (
    SELECT route, org AS origin, dest AS destination, travel_date, travel_date AS ref_dep_date,
      cap_date, trip_type, currency, (travel_date - cap_date) AS days_left,
      MIN(fare) FILTER (WHERE role = 'reference') AS fjl_price,
      MIN(fare) FILTER (WHERE role = 'competitor') AS lowest_comp_price,
      (array_agg(operator ORDER BY fare, operator) FILTER (WHERE role = 'competitor'))[1] AS lowest_competitor
    FROM vw_cfl_fjl_fares
    WHERE fare IS NOT NULL
    GROUP BY route, org, dest, travel_date, cap_date, trip_type, currency
  ) g
  WHERE g.fjl_price IS NOT NULL AND g.lowest_comp_price IS NOT NULL
) r"""

# Column sync must produce exactly these names, in this order (drift guard).
FARES_COLS = ["travel_date", "airline", "fare", "route", "origin", "destination",
              "trip_type", "cap_date", "role", "dtd_bucket", "days_left", "ship",
              "dep_time", "duration_min", "currency", "market", "product",
              "pax_fare", "veh_fare", "cab_fare", "taxes"]
RECOS_COLS = ["route", "ref_dep_date", "travel_date", "cap_date", "trip_type",
              "currency", "origin", "destination", "fjl_price", "lowest_comp_price",
              "lowest_competitor", "price_gap_pct", "price_status", "recommendation",
              "recommended_change", "days_left", "dtd_bucket"]
VERBOSE = {FARES: {"airline": "Operator"}, RECOS: {}}

NEW_DATASETS = [
    # key, name, sql, cloned-row source (WM), main_dttm_col, description
    ("fares", FARES, FARES_SQL, 32, "travel_date",
     "FJL (Fjord Line) fares from vw_cfl_fjl_fares, priced rows only. One row per "
     "point-of-sale currency (NOK/DKK/EUR) -- never aggregate across currencies; "
     "the guest token's currency RLS keeps every chart inside one."),
    ("recos", RECOS, RECOS_SQL, 33, "ref_dep_date",
     "FJL pricing recommendations: per route / sailing date / capture / trip type "
     "/ currency, Fjord Line's lowest fare vs the lowest competitor fare in the "
     "SAME currency. WinAir's gap / status / action rules."),
]

# Currency column per dataset, for the --check-charts census.
CURRENCY_COLUMN = {5: "curr_code", 20: "currency", 21: "currency"}   # + the new two

# ---------------------------------------------------------------------------
# Sources (guards: any drift ABORTS)
# ---------------------------------------------------------------------------
EXPECTED_WM_DS = {32: "wm_all_airlines_fares", 33: "wm_pricing_recommendations",
                  37: "wm_all_airlines_fares_availability"}
EXPECTED_FJL_DS = {5: "vw_cfl_cpi_fjl_snapshot",
                   20: "FJL Pricing %s Fare by Cap Date (Aggregated)" % EMDASH,
                   21: "FJL Pricing %s Fare Monitor (Row-Level)" % EMDASH}
EXPECTED_SRC_SLICES = {  # id -> (title, viz, datasource_id)
    109: ("Lowest Available Fare & Availability by Travel_Date", "mixed_timeseries", 37),
    105: ("Lowest Available Avg_Fare by Travel_Date", "echarts_timeseries_bar", 32),
    106: ("Lowest Available Avg_Fare by Travel_Date", "table", 32),
    95: ("Min/Max_Fare by Travel_Date", "echarts_timeseries_line", 32),
    100: ("Min/Max_Fare by Travel_Date", "table", 32),
    111: ("Competitor Breakdown", "echarts_timeseries_bar", 32),
    102: ("Competitor Breakdown", "table", 32),
    107: ("Fare Composition %s Base / Tax / YQ" % EMDASH, "dist_bar", 32),
    96: ("Pricing Recommendations", "table", 33),
    112: ("Pricing Recommendations %s Summary" % EMDASH, "echarts_timeseries_bar", 33),
    62: ("Route × Competitor Heatmap", "pivot_table_v2", 5),
    66: ("Vehicle vs Pax Fare by Route", "dist_bar", 5),
    65: ("Availability Overview", "pie", 5),
    69: ("Fare Trend by Cap Date", "echarts_timeseries_line", 20),
    70: ("Competitive Fare Monitor", "pivot_table_v2", 21),
}
# dash 6 nav (children order of TABS-wmTopNav) -> sub-tab labels, by source chart
EXPECTED_WM_SUBTABS = {
    "TAB-wmNav1": [("\U0001F4C8 Line", 109), ("\U0001F4CA Bar", 105), ("\U0001F4CB Table", 106)],
    "TAB-wmNav4": [("\U0001F4C8 Line", 95), ("\U0001F4CB Table", 100)],
    "TAB-wmNav3": [("\U0001F4CA Bar", 111), ("\U0001F4CB Table", 102), ("\U0001F9FE Composition", 107)],
    "TAB-wmNav2": [("\U0001F4CB Detail", 96), ("\U0001F4CA Summary", 112)],
}

# ---------------------------------------------------------------------------
# The plan. Slice ids are allotted in this order. ds: fares | recos | orig.
# ---------------------------------------------------------------------------
PLAN = [
    ("avg_line", 109, "fares", "Lowest Available Fare by Travel_Date"),
    ("avg_bar", 105, "fares", "Lowest Available Avg_Fare by Travel_Date"),
    ("avg_table", 106, "fares", "Lowest Available Avg_Fare by Travel_Date"),
    ("mm_line", 95, "fares", "Min/Max_Fare by Travel_Date"),
    ("mm_table", 100, "fares", "Min/Max_Fare by Travel_Date"),
    ("cb_bar", 111, "fares", "Competitor Breakdown"),
    ("cb_table", 102, "fares", "Competitor Breakdown"),
    ("cb_comp", 107, "fares", "Fare Composition %s Passenger / Vehicle / Cabin" % EMDASH),
    ("reco_det", 96, "recos", "Pricing Recommendations"),
    ("reco_sum", 112, "recos", "Pricing Recommendations %s Summary" % EMDASH),
    ("more_heat", 62, "orig", None),     # None = keep the source title
    ("more_veh", 66, "orig", None),
    ("more_avail", 65, "orig", None),
    ("more_trend", 69, "orig", None),
    ("more_mon", 70, "orig", None),
]
CANONICAL = [k for k, _s, ds, _t in PLAN if ds != "orig"]
FARE_CHARTS = [k for k, _s, ds, _t in PLAN if ds == "fares"]
RECO_CHARTS = [k for k, _s, ds, _t in PLAN if ds == "recos"]
ROUTE_MORE = ["more_heat", "more_veh", "more_avail"]   # ds5 has a `route` calc column

# Layout: (nav TAB id, label, sub-tabs stem, [(sub-tab label, plan key)])
NAV = [
    ("TAB-fjlNav1", "Avg_Fare", "fjlAvg",
     [("\U0001F4C8 Line", "avg_line"), ("\U0001F4CA Bar", "avg_bar"), ("\U0001F4CB Table", "avg_table")]),
    ("TAB-fjlNav2", "Min/Max_Fare", "fjlMinMax",
     [("\U0001F4C8 Line", "mm_line"), ("\U0001F4CB Table", "mm_table")]),
    ("TAB-fjlNav3", "Competitor Breakdown", "fjlComp",
     [("\U0001F4CA Bar", "cb_bar"), ("\U0001F4CB Table", "cb_table"), ("\U0001F9FE Composition", "cb_comp")]),
    ("TAB-fjlNav4", "Pricing Recommendations", "fjlReco",
     [("\U0001F4CB Detail", "reco_det"), ("\U0001F4CA Summary", "reco_sum")]),
    ("TAB-fjlNav5", "More", "fjlMore",
     [("\U0001F5FA Heatmap", "more_heat"), ("\U0001F697 Vehicle vs Pax", "more_veh"),
      ("\U0001F7E2 Availability", "more_avail"), ("\U0001F4C8 Trend by Capture Date", "more_trend"),
      ("\U0001F4CB Fare Monitor", "more_mon")]),
]
MORE_HEIGHT = {"more_heat": 60, "more_veh": 50, "more_avail": 50, "more_trend": 50, "more_mon": 80}

# Native filters, in filter-bar order: (id, name, dataset key, column, scope, description)
FILTERS = [
    ("NATIVE_FILTER-fjl-Airline", "Operator", "fares", "airline", "fare",
     "Fjord Line + competitor operators"),
    ("NATIVE_FILTER-fjl-Route", "Route (O&D)", "fares", "route", "route",
     "Origin %s Destination" % ARROW),
    ("NATIVE_FILTER-fjl-DtD", "Days to Departure", "fares", "dtd_bucket", "canonical",
     "Booking window bucket"),
    ("NATIVE_FILTER-fjl-PricePos", "Price Position", "recos", "price_status", "reco",
     "Overpriced / Aligned / Underpriced"),
    ("NATIVE_FILTER-fjl-PriceAction", "Pricing Action", "recos", "recommendation", "reco",
     "Recommended pricing action"),
    ("NATIVE_FILTER-fjl-CheapComp", "Cheapest Competitor", "recos", "lowest_competitor", "reco",
     "Lowest-priced competitor on route"),
    ("NATIVE_FILTER-fjl-DaysLeft", "Days Left", "fares", "days_left", "canonical",
     "Days left to departure"),
    ("NATIVE_FILTER-fjl-TripType", "Trip Type", "fares", "trip_type", "canonical",
     "One-way / round trip / cruise"),
]
SCOPES = {
    "fare": FARE_CHARTS,
    "route": CANONICAL + ROUTE_MORE,
    "canonical": CANONICAL,
    "reco": RECO_CHARTS,
}

# ---------------------------------------------------------------------------
# Colours (spec D2: Fjord Line red, Color Line moves off red to blue). Every
# key spelling Superset can build is bound: a key that does not match the
# series name is ignored without any error (winair palette lesson).
# ---------------------------------------------------------------------------
FJL_RED = "#D7002B"
WM_RED = "#CD1F25"
OPERATOR_COLORS = {"Fjord Line": FJL_RED, "Color Line": "#2A78D6",
                   "Go Nordic": "#1BAF7A", "DFDS": "#C08A00"}
WEBSITE_COLORS = {   # competitor_short keys (ds5 calc column) used by the More charts
    "fjordline.com": FJL_RED, "fjordline.com/nb": FJL_RED,
    "fjordline.com/dk": FJL_RED, "fjordline.com/de": FJL_RED,
    "colorline.no": "#2A78D6", "colorline.dk": "#2A78D6", "colorline.de": "#2A78D6",
    "gonordiccruiseline.no": "#1BAF7A", "gonordiccruiseline.dk": "#1BAF7A",
    "dfds.com/nb-no": "#C08A00",
}
COMPOSITE_PREFIXES = ["Lowest Available Fare", "Min Fare", "Max Fare", "Avg Fare"]
# Three distinct NON-operator hues from WinAir's palette (violet, cyan, brown).
COMPOSITION_COLORS = {"Passenger": "#8B5CF6", "Vehicle": "#0891B2", "Cabin": "#A05A2C"}
# Slice 66's twin plots the two metric labels as its series -- same hues.
PAX_VEH_COLORS = {"Avg Pax Fare": "#8B5CF6", "Avg Vehicle Fare": "#0891B2"}
RECO_COLORS = {"Reduce": FJL_RED, "Monitor": "#C08A00", "No Change": "#64748B",
               "Consider Increase": "#1BAF7A"}
AVAIL_COLORS = {"Available": "#1BAF7A", "Sold Out": "#F39C12"}
# verify_dashboard_colors.py reads colnames[1:] as series; for a pie that is the
# METRIC label, which ECharts never colours (slices are keyed by avail_label,
# bound above). Bound so the deploy gate does not fail on a non-series name.
VERIFIER_ONLY = {"Records": "#64748B"}


def build_label_colors():
    out = {}
    for op, hexv in OPERATOR_COLORS.items():
        out[op] = hexv
        out["%s (1)" % op] = hexv
        for pfx in COMPOSITE_PREFIXES:
            out["%s, %s" % (pfx, op)] = hexv          # pivot+flatten order
            out["%s, %s" % (op, pfx)] = hexv          # the other word order
            out["%s, %s (1)" % (pfx, op)] = hexv      # mixed_timeseries query-B twin
    out.update(WEBSITE_COLORS)
    out.update(COMPOSITION_COLORS)
    out.update(PAX_VEH_COLORS)
    out.update(RECO_COLORS)
    out.update(AVAIL_COLORS)
    out.update(VERIFIER_ONLY)
    return out


LABEL_COLORS = build_label_colors()

# dash 6 css -> dash 10 css. (old, new, exact occurrence count)
CSS_SUBS = [
    ("WM-EMBED-HIDE-FILTERBAR v1 (dash 6 ONLY -- do not copy to other dashboards)",
     "FJL-EMBED-HIDE-FILTERBAR v1 (dash 10 ONLY -- do not copy to other dashboards)", 1),
    ("The teal\n   WinairTopFilterBar drives the same 11 native filters via the native_filters\n   urlParam;",
     "The CPI\n   app's own filter bar drives the same native filters via the native_filters\n   urlParam;", 1),
    ("end WM-EMBED-HIDE-FILTERBAR v1", "end FJL-EMBED-HIDE-FILTERBAR v1", 1),
    ("WM-EMBED-HIDE-TOPTABS v1 (dash 6 ONLY -- do not copy to other dashboards)",
     "FJL-EMBED-HIDE-TOPTABS v1 (dash 10 ONLY -- do not copy to other dashboards)", 1),
    ("disables this block AND WM-EMBED-HIDE-FILTERBAR v1",
     "disables this block AND FJL-EMBED-HIDE-FILTERBAR v1", 1),
    ("end WM-EMBED-HIDE-TOPTABS v1", "end FJL-EMBED-HIDE-TOPTABS v1", 1),
    ("#TABS-wmTopNav", "#TABS-fjlTopNav", 2),
    ("WM-TAB-INK-RED v1: active-tab underline in WinAir brand red",
     "FJL-TAB-INK-RED v1: active-tab underline in Fjord Line brand red", 1),
    ("end WM-TAB-INK-RED v1", "end FJL-TAB-INK-RED v1", 1),
    ("background: %s !important;" % WM_RED, "background: %s !important;" % FJL_RED, 1),
]
EMBED_GATE = "#app[data-bootstrap*='\"embedded\": {\"dashboard_id\"']"
CSS_MARKERS = ["FJL-EMBED-HIDE-FILTERBAR v1", "FJL-EMBED-HIDE-TOPTABS v1", "FJL-TAB-INK-RED v1"]

# Tables a new dashboard needs. The authorizer allows INSERT into these only.
INSERT_ALLOW = {"tables", "table_columns", "sql_metrics", "sqlatable_user", "slices",
                "slice_user", "dashboards", "dashboard_user", "dashboard_roles",
                "dashboard_slices", "embedded_dashboards", BACKUP_TABLE}
# Rows hashed for the byte-identical proof: (table, primary key)
PROTECTED = [("dashboards", "id"), ("slices", "id"), ("tables", "id"),
             ("table_columns", "id"), ("sql_metrics", "id"), ("dashboard_slices", "id"),
             ("embedded_dashboards", "uuid"), ("dashboard_user", "id"), ("slice_user", "id"),
             ("sqlatable_user", "id"), ("dashboard_roles", "id")]


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _now():
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S.%f")


def _ist_stamp():
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    return datetime.datetime.now(ist).strftime("%Y%m%dT%H%M%S")


def expect(cond, msg):
    if not cond:
        raise RuntimeError("EXPECTATION FAILED (state drifted; aborting): %s" % msg)


def table_cols(cur, table):
    return [r[1] for r in cur.execute("PRAGMA table_info(%s)" % table)]


def fetch_row(cur, table, rid, pk="id"):
    cols = table_cols(cur, table)
    row = cur.execute('SELECT %s FROM %s WHERE "%s"=?' % (
        ",".join('"%s"' % c for c in cols), table, pk), (rid,)).fetchone()
    expect(row is not None, "%s %s=%s missing" % (table, pk, rid))
    return dict(zip(cols, row))


def insert_row(cur, table, row):
    cols = list(row.keys())
    cur.execute('INSERT INTO %s (%s) VALUES (%s)' % (
        table, ",".join('"%s"' % c for c in cols), ",".join(["?"] * len(cols))),
        [row[k] for k in cols])
    return cur.lastrowid


def jsonable(v):
    return v.hex() if isinstance(v, (bytes, bytearray)) else v


def uuid_str(b):
    return str(uuidlib.UUID(bytes=b)) if isinstance(b, (bytes, bytearray)) else str(b)


def backup_exists(cur):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (BACKUP_TABLE,)).fetchone() is not None


# ---------------------------------------------------------------------------
# the write guard
# ---------------------------------------------------------------------------

class _Guard:
    """sqlite3 authorizer: the database itself refuses anything but the plan.

    phase 'plan'   INSERT into INSERT_ALLOW only; UPDATE / DELETE / DROP /
                   ALTER denied everywhere.
    phase 'marker' as 'plan', plus CREATE TABLE of the marker table (and the
                   sqlite_master bookkeeping that statement implies).
    phase 'revert' DELETE from INSERT_ALLOW only + DROP of the marker table;
                   INSERT / UPDATE denied everywhere.
    phase 'ro'     no writes at all.
    """

    def __init__(self):
        self.phase = "ro"
        self.denied = []

    def __call__(self, action, arg1, arg2, dbname, source):
        p = self.phase
        ok, deny = sqlite3.SQLITE_OK, sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_INSERT:
            if p in ("plan", "marker") and arg1 in INSERT_ALLOW:
                return ok
            if p == "marker" and arg1 in ("sqlite_master", "sqlite_schema"):
                return ok
            self.denied.append(("INSERT", arg1))
            return deny
        if action == sqlite3.SQLITE_UPDATE:
            if p in ("marker", "revert") and arg1 in ("sqlite_master", "sqlite_schema"):
                return ok
            self.denied.append(("UPDATE", arg1, arg2))
            return deny
        if action == sqlite3.SQLITE_DELETE:
            if p == "revert" and arg1 in INSERT_ALLOW:
                return ok
            if p == "revert" and arg1 in ("sqlite_master", "sqlite_schema"):
                return ok
            self.denied.append(("DELETE", arg1))
            return deny
        if action == sqlite3.SQLITE_CREATE_TABLE:
            if p == "marker" and arg1 == BACKUP_TABLE:
                return ok
            self.denied.append(("CREATE TABLE", arg1))
            return deny
        if action == sqlite3.SQLITE_DROP_TABLE:
            if p == "revert" and arg1 == BACKUP_TABLE:
                return ok
            self.denied.append(("DROP TABLE", arg1))
            return deny
        if action in (sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_INDEX,
                      sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_CREATE_TRIGGER,
                      sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
                      sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_CREATE_TEMP_TABLE,
                      sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
                      sqlite3.SQLITE_CREATE_TEMP_INDEX):
            self.denied.append(("DDL", action, arg1))
            return deny
        return ok


# ---------------------------------------------------------------------------
# digests: the byte-identical proof
# ---------------------------------------------------------------------------

def row_digests(cur):
    out = {}
    for table, pk in PROTECTED:
        cols = table_cols(cur, table)
        d = {}
        for row in cur.execute("SELECT %s FROM %s" % (",".join('"%s"' % c for c in cols), table)):
            rec = dict(zip(cols, row))
            key = jsonable(rec[pk])
            blob = json.dumps([[c, jsonable(v)] for c, v in zip(cols, row)],
                              default=str, ensure_ascii=True)
            d[str(key)] = hashlib.sha256(blob.encode("utf-8")).hexdigest()
        out[table] = d
    return out


def compare_digests(before, after, created, expect_created_present):
    """-> (unchanged_count, problems). created: {table: [keys]} (keys as str)."""
    problems, unchanged = [], 0
    for table, _pk in PROTECTED:
        b, a = before.get(table, {}), after.get(table, {})
        mine = {str(k) for k in created.get(table, [])}
        for k, h in b.items():
            if k in mine:
                problems.append("%s %s was pre-existing yet recorded as created" % (table, k))
            elif k not in a:
                problems.append("%s %s DISAPPEARED" % (table, k))
            elif a[k] != h:
                problems.append("%s %s CHANGED" % (table, k))
            else:
                unchanged += 1
        for k in a:
            if k not in b and k not in mine:
                problems.append("%s %s is new and NOT ours (another writer?)" % (table, k))
        for k in mine:
            if expect_created_present and k not in a:
                problems.append("%s %s (created) is missing" % (table, k))
            if not expect_created_present and k in a:
                problems.append("%s %s (created) still present" % (table, k))
    return unchanged, problems


# ---------------------------------------------------------------------------
# layout helpers (ported from parity_pw_rebuild.py / jy_topnav_embed.py)
# ---------------------------------------------------------------------------

def validate_layout(pos):
    problems = []
    nodes = {k: v for k, v in pos.items() if isinstance(v, dict)}
    for k, v in nodes.items():
        for child in v.get("children", []) or []:
            if child not in nodes:
                problems.append("dangling child ref: %s -> %s" % (k, child))
    seen = {}
    for k, v in nodes.items():
        for child in v.get("children", []) or []:
            if child in seen:
                problems.append("node %s referenced by both %s and %s" % (child, seen[child], k))
            seen[child] = k
    reached, stack = set(), [("ROOT_ID", [])]
    while stack:
        nid, chain = stack.pop()
        if nid not in nodes:
            continue
        if nid in reached:
            problems.append("cycle or re-entry at %s" % nid)
            continue
        reached.add(nid)
        if nid != "ROOT_ID":
            if nodes[nid].get("parents") != chain:
                problems.append("parents mismatch %s" % nid)
        for child in nodes[nid].get("children", []) or []:
            stack.append((child, chain + [nid]))
    unreachable = set(nodes) - reached - {"HEADER_ID"}
    if unreachable:
        problems.append("unreachable nodes: %s" % sorted(unreachable))
    for k, v in nodes.items():
        if v.get("type") == "TAB" and not isinstance(v.get("meta"), dict):
            problems.append("TAB %s has non-dict meta" % k)
        if v.get("type") == "ROW":
            w = sum(nodes[c]["meta"].get("width", 0) for c in v.get("children", []) or []
                    if c in nodes and nodes[c].get("type") == "CHART")
            if w > 12:
                problems.append("ROW %s width %d > 12" % (k, w))
    return problems


def rewrite_parents(pos):
    nodes = {k: v for k, v in pos.items() if isinstance(v, dict)}
    queue = [("ROOT_ID", [])]
    while queue:
        nid, chain = queue.pop(0)
        if nid not in nodes:
            continue
        if nid != "ROOT_ID":
            nodes[nid]["parents"] = chain
        for child in nodes[nid].get("children", []) or []:
            queue.append((child, chain + [nid]))


def layout_chart_order(pos):
    out = []

    def walk(nid):
        n = pos.get(nid) or {}
        if n.get("type") == "CHART":
            out.append(n["meta"]["chartId"])
        for c in n.get("children", []) or []:
            walk(c)
    walk("ROOT_ID")
    return out


# ---------------------------------------------------------------------------
# column sync through Superset itself (read-only: one LIMIT 1 query per dataset)
# ---------------------------------------------------------------------------

def sync_columns(database_id):
    """{dataset name: [{column_name, type, is_dttm}]} via get_columns_description,
    the exact call SqlaTable.fetch_metadata() makes for a virtual dataset."""
    import logging
    import warnings
    logging.disable(logging.WARNING)
    warnings.simplefilter("ignore")
    sys.path.insert(0, "/app")
    from superset.app import create_app
    app = create_app()
    out = {}
    with app.app_context():
        from superset import db
        from superset.models.core import Database
        from superset.connectors.sqla.utils import get_columns_description
        try:
            database = db.session.query(Database).filter_by(id=database_id).one()
            for _k, name, sql, _src, _dttm, _desc in NEW_DATASETS:
                cols = get_columns_description(database, "public", sql)
                out[name] = [{"column_name": c["column_name"], "type": c["type"],
                              "is_dttm": bool(c["is_dttm"])} for c in cols]
        finally:
            db.session.rollback()
            db.session.remove()
            db.engine.dispose()
    logging.disable(logging.NOTSET)
    return out


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------

def preflight(cur):
    st = {}
    expect(not backup_exists(cur), "%s exists -- already applied (--verify / --revert)" % BACKUP_TABLE)
    for name in (FARES, RECOS):
        expect(cur.execute("SELECT 1 FROM tables WHERE table_name=?", (name,)).fetchone() is None,
               "dataset %r already exists" % name)
    expect(cur.execute("SELECT 1 FROM dashboards WHERE slug=? OR dashboard_title=?",
                       (DASH_SLUG, DASH_TITLE)).fetchone() is None,
           "a dashboard titled %r / slug %r already exists" % (DASH_TITLE, DASH_SLUG))

    # dash 6: canonical shape
    r = fetch_row(cur, "dashboards", SRC_DASH)
    st["dash6"] = r
    pos6 = json.loads(r["position_json"])
    jm6 = json.loads(r["json_metadata"])
    st["pos6"], st["jm6"], st["css6"] = pos6, jm6, r["css"] or ""
    expect(pos6.get("GRID_ID", {}).get("children") == ["TABS-wmTopNav"],
           "dash 6 GRID_ID children drifted")
    expect(pos6["TABS-wmTopNav"]["children"] ==
           ["TAB-wmNav1", "TAB-wmNav4", "TAB-wmNav3", "TAB-wmNav2", "TAB-wmNav5"],
           "TABS-wmTopNav children drifted")
    wm_chart_meta = {}
    for nav, subs in EXPECTED_WM_SUBTABS.items():
        sub_tabs = pos6[nav]["children"]
        expect(len(sub_tabs) == 1 and pos6[sub_tabs[0]]["type"] == "TABS",
               "dash 6 %s is not a single sub-TABS" % nav)
        tabs = pos6[sub_tabs[0]]["children"]
        expect(len(tabs) == len(subs), "dash 6 %s sub-tab count drifted" % nav)
        for tab_id, (label, src) in zip(tabs, subs):
            expect(pos6[tab_id]["meta"].get("text") == label,
                   "dash 6 %s label %r != %r" % (tab_id, pos6[tab_id]["meta"].get("text"), label))
            rows = pos6[tab_id]["children"]
            expect(len(rows) == 1, "dash 6 %s has %d rows" % (tab_id, len(rows)))
            charts = pos6[rows[0]]["children"]
            expect(len(charts) == 1, "dash 6 %s row has %d charts" % (tab_id, len(charts)))
            meta = pos6[charts[0]]["meta"]
            expect(meta.get("chartId") == src, "dash 6 %s chart %s != %s"
                   % (tab_id, meta.get("chartId"), src))
            wm_chart_meta[src] = meta
    st["wm_chart_meta"] = wm_chart_meta
    expect(validate_layout(pos6) == [], "dash 6 layout invalid")
    css6 = st["css6"]
    for old, _new, n in CSS_SUBS:
        expect(css6.count(old) == n, "dash 6 css: %r occurs %d times, expected %d"
               % (old[:50], css6.count(old), n))
    expect(css6.upper().count(WM_RED) == 1, "dash 6 css: %s count drifted" % WM_RED)

    # source datasets
    for dsid, name in list(EXPECTED_WM_DS.items()) + list(EXPECTED_FJL_DS.items()):
        r = cur.execute("SELECT table_name FROM tables WHERE id=?", (dsid,)).fetchone()
        expect(r is not None and r[0] == name, "dataset %d name drifted: %r" % (dsid, r))
    db_id = cur.execute("SELECT database_id FROM tables WHERE id=32").fetchone()[0]
    dbname = cur.execute("SELECT database_name FROM dbs WHERE id=?", (db_id,)).fetchone()
    expect(dbname and dbname[0] == "CPI PostgreSQL", "ds32 database is %r" % (dbname,))
    st["database_id"] = db_id
    route = cur.execute("SELECT expression FROM table_columns WHERE table_id=5 AND column_name='route'").fetchone()
    expect(route is not None and route[0] == "org || ' %s ' || dest" % ARROW,
           "ds5 has no `route` calc column in the 'A %s B' format: %r" % (ARROW, route))

    # source slices
    for sid, (title, viz, dsid) in EXPECTED_SRC_SLICES.items():
        r = cur.execute("SELECT slice_name, viz_type, datasource_id, datasource_type FROM slices "
                        "WHERE id=?", (sid,)).fetchone()
        expect(r is not None, "slice %d missing" % sid)
        expect((r[0], r[1], r[2], r[3]) == (title, viz, dsid, "table"),
               "slice %d drifted: %r" % (sid, r))
    links6 = sorted(x[0] for x in cur.execute(
        "SELECT slice_id FROM dashboard_slices WHERE dashboard_id=?", (SRC_DASH,)))
    expect(set(s for s in EXPECTED_SRC_SLICES if EXPECTED_SRC_SLICES[s][2] in (32, 33, 37)) <= set(links6),
           "WM source slices are not all on dash 6")
    links2 = sorted(x[0] for x in cur.execute(
        "SELECT slice_id FROM dashboard_slices WHERE dashboard_id=?", (FJL_LEGACY_DASH,)))
    expect({62, 65, 66, 69, 70} <= set(links2), "FJL source slices are not all on dash 2")
    emb6 = cur.execute("SELECT allow_domain_list FROM embedded_dashboards WHERE dashboard_id=?",
                       (SRC_DASH,)).fetchall()
    expect(len(emb6) == 1, "dash 6 has %d embedded rows" % len(emb6))
    st["allow_domain_list"] = emb6[0][0]
    return st


# ---------------------------------------------------------------------------
# slice transforms
# ---------------------------------------------------------------------------

FMT_KEYS = {"y_axis_format", "d3NumberFormat", "number_format", "valueFormat"}


def defare(o):
    """'$,.0f' / '$,.2f' -> ',.0f'; '+$,.2f' -> '+,.0f'; ' ($)' dropped from titles."""
    if isinstance(o, dict):
        for k, v in list(o.items()):
            if isinstance(v, str):
                if k in FMT_KEYS and "$" in v:
                    o[k] = v.replace("$", "").replace(".2f", ".0f")
                elif "($)" in v:
                    o[k] = v.replace(" ($)", "").replace("($)", "")
            else:
                defare(v)
    elif isinstance(o, list):
        for x in o:
            defare(x)


def remap(o, dsmap, new_slice_id, new_dash):
    if isinstance(o, dict):
        for k in list(o.keys()):
            v = o[k]
            if k == "datasource" and isinstance(v, str) and v.endswith("__table"):
                old = int(v.split("__")[0])
                o[k] = "%d__table" % dsmap.get(old, old)
            elif k == "datasource" and isinstance(v, dict) and "id" in v:
                v["id"] = dsmap.get(v["id"], v["id"])
            elif k == "dashboards" and isinstance(v, list):
                o[k] = [new_dash]
            elif k == "slice_id":
                o[k] = new_slice_id
            elif k == "label_colors" and isinstance(v, dict):
                o[k] = dict(LABEL_COLORS)
            else:
                remap(v, dsmap, new_slice_id, new_dash)
    elif isinstance(o, list):
        for x in o:
            remap(x, dsmap, new_slice_id, new_dash)


def _sql_metric(expr, label, option):
    return {"expressionType": "SQL", "sqlExpression": expr, "label": label,
            "hasCustomLabel": True, "optionName": option}


LINE_DROP = {"metrics_b", "groupby_b", "adhoc_filters_b", "row_limit_b", "order_desc_b",
             "seriesTypeB", "yAxisIndex", "yAxisIndexB", "show_value_b", "stack_b",
             "area_b", "markerEnabledB", "markerSizeB", "resample_method_b",
             "resample_rule_b"}


def transform(key, params, qc):
    """Per-slice changes on top of remap(). Mutates params and qc."""
    q0 = qc["queries"][0] if qc and qc.get("queries") else None
    if key == "avg_line":
        # 109 minus availability query B: a plain line of MIN fare by operator.
        for k in LINE_DROP:
            params.pop(k, None)
        params["viz_type"] = "echarts_timeseries_line"
        qc["queries"] = [q0]
    elif key == "cb_bar":
        params["x_axis"] = {"expressionType": "SQL", "sqlExpression": "airline", "label": "Operator"}
        params["x_axis_title"] = "Operator"
        q0["columns"][0] = {"columnType": "BASE_AXIS", "sqlExpression": "airline",
                            "label": "Operator", "expressionType": "SQL"}
        piv = q0["post_processing"][0]
        expect(piv["operation"] == "pivot" and piv["options"]["index"] == ["Airline"],
               "slice 111 qc pivot drifted")
        piv["options"]["index"] = ["Operator"]
    elif key == "cb_comp":
        mets = [_sql_metric("COALESCE(ROUND(AVG(NULLIF(pax_fare, 0))::numeric, 2), 0)",
                            "Passenger", "metric_fjl_pax_fare"),
                _sql_metric("COALESCE(ROUND(AVG(NULLIF(veh_fare, 0))::numeric, 2), 0)",
                            "Vehicle", "metric_fjl_veh_fare"),
                _sql_metric("COALESCE(ROUND(AVG(NULLIF(cab_fare, 0))::numeric, 2), 0)",
                            "Cabin", "metric_fjl_cab_fare")]
        params["metrics"] = copy.deepcopy(mets)
        params["x_axis_label"] = "Operator"
        params["y_axis_label"] = "Avg fare component"
        q0["metrics"] = copy.deepcopy(mets)
        q0["orderby"] = [[copy.deepcopy(mets[0]), False]]
    elif key == "reco_det":
        cols = ["route", "ref_dep_date", "fjl_price", "lowest_comp_price", "lowest_competitor",
                "price_status", "recommendation", "recommended_change", "currency"]
        expect(params["all_columns"] == ["route", "ref_dep_date", "wm_price", "lowest_comp_price",
                                         "lowest_competitor", "price_status", "recommendation",
                                         "recommended_change_usd"], "slice 96 columns drifted")
        params["all_columns"] = list(cols)
        params["order_by_cols"] = ['["recommended_change",true]']
        cc = params["column_config"]
        new_cc = {}
        for c in cols:
            if c == "fjl_price":
                new_cc[c] = dict(cc["wm_price"])
            elif c == "recommended_change":
                new_cc[c] = dict(cc["recommended_change_usd"])
            elif c == "currency":
                new_cc[c] = {"columnWidth": 70, "showCellBars": False}
            else:
                new_cc[c] = dict(cc[c])
        params["column_config"] = new_cc
        q0["columns"] = list(cols)
    elif key == "more_trend":
        # The saved query_context of slice 69 predates post_processing; the
        # dashboard rebuilds the query from params, so give the API-facing copy
        # the same pivot the frontend applies (series "Min Fare, Fjord Line").
        mets = [m["label"] for m in q0["metrics"]]
        q0["post_processing"] = [
            {"operation": "pivot", "options": {
                "index": ["cap_date"], "columns": ["competitor"],
                "aggregates": {m: {"operator": "mean"} for m in mets},
                "drop_missing_columns": False}},
            {"operation": "flatten"}]
        q0["series_columns"] = ["competitor"]
        q0["time_offsets"] = []
    if not key.startswith("more_"):
        defare(params)
        defare(qc)
    if key == "cb_comp":
        params["y_axis_format"] = ",.0f"


FORBIDDEN_IN_BLOBS = ['"32__table"', '"33__table"', '"37__table"', "wm_price",
                      "recommended_change_usd", '"dashboards": [6]', '"dashboards": [2]',
                      "availability_status", "metrics_b", "($)", "base_fare", '"yq"']


def assert_clean(blob, what, canonical):
    for bad in FORBIDDEN_IN_BLOBS:
        expect(bad not in blob, "%s still contains %r" % (what, bad))
    if canonical:
        for k in FMT_KEYS:
            expect('"%s": "$' % k not in blob and '"%s": "+$' % k not in blob,
                   "%s has a $ format in %s" % (what, k))


# ---------------------------------------------------------------------------
# the plan (runs against any connection: in-memory copy or the live DB)
# ---------------------------------------------------------------------------

def plan(cur, st, synced, guard):
    created = {t: [] for t, _pk in PROTECTED}
    now = _now()

    # ---- id allotment ----
    base_ds = cur.execute("SELECT max(id) FROM tables").fetchone()[0] + 1
    ds_ids = {"fares": base_ds, "recos": base_ds + 1}
    base_sl = cur.execute("SELECT max(id) FROM slices").fetchone()[0] + 1
    slice_ids = {key: base_sl + i for i, (key, _s, _d, _t) in enumerate(PLAN)}
    dash_id = cur.execute("SELECT max(id) FROM dashboards").fetchone()[0] + 1
    print("\n-- ID ALLOTMENT ----------------------------------------------")
    print("  datasets  %s=%d  %s=%d" % (FARES, ds_ids["fares"], RECOS, ds_ids["recos"]))
    for key, src, ds, title in PLAN:
        print("  slice %3d <- %3d  %-10s %s" % (slice_ids[key], src, key, ascii(title or "(source title)")))
    print("  dashboard %d" % dash_id)

    # ---- datasets ----
    print("\n-- DATASETS --------------------------------------------------")
    tc_id = cur.execute("SELECT max(id) FROM table_columns").fetchone()[0]
    m_id = cur.execute("SELECT max(id) FROM sql_metrics").fetchone()[0]
    for key, name, sql, src, dttm, desc in NEW_DATASETS:
        new = ds_ids[key]
        cols = synced[name]
        expected = FARES_COLS if key == "fares" else RECOS_COLS
        expect([c["column_name"] for c in cols] == expected,
               "%s column sync returned %s" % (name, [c["column_name"] for c in cols]))
        row = fetch_row(cur, "tables", src)
        row.update({
            "id": new, "table_name": name, "sql": sql, "main_dttm_col": dttm,
            "description": desc, "database_id": st["database_id"], "schema": "public",
            "perm": "[CPI PostgreSQL].[%s](id:%d)" % (name, new),
            "schema_perm": "[CPI PostgreSQL].[public]",
            "uuid": uuidlib.uuid4().bytes, "created_on": now, "changed_on": now,
            "created_by_fk": 1, "changed_by_fk": 1, "params": None, "extra": None,
            "template_params": None, "fetch_values_predicate": None,
        })
        insert_row(cur, "tables", row)
        created["tables"].append(new)
        for c in cols:
            tc_id += 1
            insert_row(cur, "table_columns", {
                "created_on": now, "changed_on": now, "id": tc_id, "table_id": new,
                "column_name": c["column_name"], "is_dttm": 1 if c["is_dttm"] else 0,
                "is_active": 1, "type": c["type"], "groupby": 1, "filterable": 1,
                "description": None, "created_by_fk": 1, "changed_by_fk": 1,
                "expression": None, "verbose_name": VERBOSE[name].get(c["column_name"]),
                "python_date_format": None, "uuid": uuidlib.uuid4().bytes, "extra": None,
                "advanced_data_type": None,
            })
            created["table_columns"].append(tc_id)
        for mid in [r[0] for r in cur.execute(
                "SELECT id FROM sql_metrics WHERE table_id=? ORDER BY id", (src,))]:
            d = fetch_row(cur, "sql_metrics", mid)
            expect(d["metric_name"] == "count" and d["expression"] == "COUNT(*)",
                   "ds%d metric %r is not the plain count" % (src, d["metric_name"]))
            m_id += 1
            d.update({"id": m_id, "table_id": new, "uuid": uuidlib.uuid4().bytes,
                      "created_on": now, "changed_on": now})
            insert_row(cur, "sql_metrics", d)
            created["sql_metrics"].append(m_id)
        for (uid,) in cur.execute("SELECT user_id FROM sqlatable_user WHERE table_id=?",
                                  (src,)).fetchall():
            created["sqlatable_user"].append(
                insert_row(cur, "sqlatable_user", {"user_id": uid, "table_id": new}))
        print("  %d %-30s %d columns (%s), %d metric(s), main_dttm_col=%s"
              % (new, name, len(cols), ", ".join("%s:%s" % (c["column_name"], c["type"])
                                                  for c in cols[:4]) + ", ...",
                 len([1 for _ in cur.execute("SELECT 1 FROM sql_metrics WHERE table_id=?", (new,))]),
                 dttm))
    ds_cols = {ds_ids[k]: (FARES_COLS if k == "fares" else RECOS_COLS) for k in ds_ids}

    # ---- slices ----
    print("\n-- SLICES ----------------------------------------------------")
    dsmap = {32: ds_ids["fares"], 37: ds_ids["fares"], 33: ds_ids["recos"]}
    slice_uuid = {}
    slice_title = {}
    for key, src, dskey, title in PLAN:
        new = slice_ids[key]
        row = fetch_row(cur, "slices", src)
        params = json.loads(row["params"])
        qc = json.loads(row["query_context"]) if row["query_context"] else None
        expect(qc is not None, "slice %d has no query_context" % src)
        remap(params, dsmap, new, dash_id)
        remap(qc, dsmap, new, dash_id)
        transform(key, params, qc)
        params["slice_id"] = new
        params["dashboards"] = [dash_id]      # 69/70 were saved without the key
        fd = qc.get("form_data") or {}
        extras = {k: fd[k] for k in ("force", "result_format", "result_type") if k in fd}
        qc["form_data"] = dict(copy.deepcopy(params), **extras)
        qc["form_data"]["slice_id"] = new
        if dskey == "orig":
            newds = row["datasource_id"]
            ds_name, perm = row["datasource_name"], row["perm"]
        else:
            newds = ds_ids[dskey]
            name = FARES if dskey == "fares" else RECOS
            ds_name = "public.%s" % name
            perm = "[CPI PostgreSQL].[%s](id:%d)" % (name, newds)
        expect(params.get("datasource") in (None, "%d__table" % newds),
               "slice %s params datasource %r" % (key, params.get("datasource")))
        expect(qc["datasource"]["id"] == newds, "slice %s qc datasource" % key)
        params_s = json.dumps(params)
        qc_s = json.dumps(qc)
        assert_clean(params_s, "slice %s params" % key, dskey != "orig")
        assert_clean(qc_s, "slice %s query_context" % key, dskey != "orig")
        if dskey != "orig":   # every plainly-named column must exist on the dataset
            refs = set(params.get("groupby") or []) | set(params.get("all_columns") or [])
            refs |= {f["subject"] for f in params.get("adhoc_filters") or [] if "subject" in f}
            if isinstance(params.get("x_axis"), str):
                refs.add(params["x_axis"])
            for q in qc["queries"]:
                refs |= {c for c in q.get("columns") or [] if isinstance(c, str)}
                refs |= {f["col"] for f in q.get("filters") or [] if isinstance(f.get("col"), str)}
            missing = refs - set(ds_cols[newds])
            expect(not missing, "slice %s references %s not on dataset %d" % (key, missing, newds))
        su = uuidlib.uuid4()
        slice_uuid[key] = str(su)
        final_title = title or row["slice_name"]
        slice_title[key] = final_title
        description = row["description"]
        if key == "cb_comp":
            description = ("Passenger / Vehicle / Cabin split of the average fare per operator, "
                           "inside the one currency the dashboard is scoped to. Rows without a "
                           "component are excluded (NULLIF); cabin fares exist on cruises only.")
        row.update({
            "id": new, "uuid": su.bytes, "slice_name": final_title,
            "viz_type": params["viz_type"], "datasource_type": "table",
            "datasource_id": newds, "datasource_name": ds_name, "perm": perm,
            "schema_perm": "[CPI PostgreSQL].[public]", "params": params_s,
            "query_context": qc_s, "description": description,
            "created_on": now, "changed_on": now, "created_by_fk": 1, "changed_by_fk": 1,
            "last_saved_at": None, "last_saved_by_fk": None, "cache_timeout": None,
            "certified_by": None, "certification_details": None,
        })
        insert_row(cur, "slices", row)
        created["slices"].append(new)
        for (uid,) in cur.execute("SELECT user_id FROM slice_user WHERE slice_id=?",
                                  (src,)).fetchall():
            created["slice_user"].append(
                insert_row(cur, "slice_user", {"user_id": uid, "slice_id": new}))
        print("  %3d <- %3d  ds %-3d %-24s %s" % (new, src, newds, params["viz_type"],
                                               ascii(final_title)))

    # ---- position_json ----
    print("\n-- LAYOUT ----------------------------------------------------")
    pos = {
        "DASHBOARD_VERSION_KEY": "v2",
        "ROOT_ID": {"children": ["GRID_ID"], "id": "ROOT_ID", "type": "ROOT"},
        "GRID_ID": {"children": ["TABS-fjlTopNav"], "id": "GRID_ID", "parents": [], "type": "GRID"},
        "HEADER_ID": {"id": "HEADER_ID", "meta": {"text": DASH_TITLE}, "type": "HEADER"},
        "TABS-fjlTopNav": {"children": [n[0] for n in NAV], "id": "TABS-fjlTopNav",
                           "meta": {}, "parents": [], "type": "TABS"},
    }
    src_of = {key: src for key, src, _d, _t in PLAN}
    for nav_id, label, stem, subs in NAV:
        sub_id = "TABS-%s" % stem
        pos[nav_id] = {"children": [sub_id], "id": nav_id,
                       "meta": {"text": label, "defaultText": "Tab title", "placeholder": "Tab title"},
                       "parents": [], "type": "TAB"}
        pos[sub_id] = {"children": [], "id": sub_id, "meta": {}, "parents": [], "type": "TABS"}
        for i, (sub_label, key) in enumerate(subs):
            tab_id, row_id, chart_id = ("TAB-%s-%d" % (stem, i), "ROW-%s-%d" % (stem, i),
                                        "CHART-%s-%d" % (stem, i))
            pos[sub_id]["children"].append(tab_id)
            pos[tab_id] = {"children": [row_id], "id": tab_id,
                           "meta": {"defaultText": sub_label, "placeholder": sub_label, "text": sub_label},
                           "parents": [], "type": "TAB"}
            pos[row_id] = {"children": [chart_id], "id": row_id,
                           "meta": {"background": "BACKGROUND_TRANSPARENT"},
                           "parents": [], "type": "ROW"}
            if key.startswith("more_"):
                meta = {"chartId": slice_ids[key], "height": MORE_HEIGHT[key],
                        "sliceName": slice_title[key], "uuid": slice_uuid[key], "width": 12}
            else:
                wm = st["wm_chart_meta"][src_of[key]]
                name = wm["sliceName"]
                if key == "avg_line":
                    name = slice_title[key]
                elif key == "cb_comp":
                    name = slice_title[key]
                meta = {"chartId": slice_ids[key], "height": wm["height"], "sliceName": name,
                        "uuid": slice_uuid[key], "width": 12}
                if wm.get("sliceNameOverride"):
                    meta["sliceNameOverride"] = wm["sliceNameOverride"]
            pos[chart_id] = {"children": [], "id": chart_id, "meta": meta, "parents": [],
                             "type": "CHART"}
        print("  %-12s %-24s %s" % (nav_id, ascii(label), [s[1] for s in subs]))
    rewrite_parents(pos)
    problems = validate_layout(pos)
    expect(problems == [], "new layout INVALID: %s" % problems)
    order = layout_chart_order(pos)
    expect(sorted(order) == sorted(slice_ids.values()), "layout charts != new slices")
    print("  validation: 0 problems; %d charts laid out" % len(order))

    # ---- json_metadata ----
    jm6 = st["jm6"]
    jm = copy.deepcopy(jm6)
    all_ids = order
    filters = []
    by_key = slice_ids
    tmpl = None
    for f in jm6.get("native_filter_configuration") or []:
        if f.get("id") == "NATIVE_FILTER-Airline":
            tmpl = f
    expect(tmpl is not None, "dash 6 NATIVE_FILTER-Airline missing (template)")
    for fid, name, dskey, col, scope, desc in FILTERS:
        f = copy.deepcopy(tmpl)
        in_scope = [by_key[k] for k in _keys_in_layout_order(order, by_key) if k in SCOPES[scope]]
        f.update({
            "id": fid, "name": name, "description": desc,
            "targets": [{"datasetId": ds_ids[dskey], "column": {"name": col}}],
            "scope": {"rootPath": ["ROOT_ID"], "excluded": [s for s in all_ids if s not in in_scope]},
            "chartsInScope": in_scope, "tabsInScope": [],
        })
        f["controlValues"] = {"enableEmptyFilter": False, "defaultToFirstItem": False,
                              "multiSelect": True, "searchAllOptions": False,
                              "inverseSelection": False}
        f["defaultDataMask"] = {"extraFormData": {}, "filterState": {}, "ownState": {}}
        f["cascadeParentIds"] = []
        expect(col in (FARES_COLS if dskey == "fares" else RECOS_COLS),
               "filter %s column %s not on dataset" % (fid, col))
        filters.append(f)
    jm["native_filter_configuration"] = filters
    jm["label_colors"] = dict(LABEL_COLORS)
    jm["shared_label_colors"] = {}
    jm["color_scheme"] = "rts_cpi_palette"
    jm["color_scheme_domain"] = [FJL_RED if str(h).upper() == WM_RED else h
                                 for h in jm6.get("color_scheme_domain") or []]
    jm["global_chart_configuration"] = {"scope": {"rootPath": ["ROOT_ID"], "excluded": []},
                                        "chartsInScope": list(all_ids)}
    wm2new = {src: slice_ids[key] for key, src, _d, _t in PLAN}
    newcc = {}
    for k, v in (jm6.get("chart_configuration") or {}).items():
        if int(k) not in wm2new or int(k) not in _wm_source_ids():
            continue
        v = copy.deepcopy(v)
        v["id"] = wm2new[int(k)]
        cf = v.get("crossFilters", {})
        if isinstance(cf.get("chartsInScope"), list):
            cf["chartsInScope"] = [wm2new[x] for x in cf["chartsInScope"] if x in wm2new
                                   and x in _wm_source_ids()]
        newcc[str(wm2new[int(k)])] = v
    jm["chart_configuration"] = newcc
    jm["expanded_slices"] = {}
    jm["timed_refresh_immune_slices"] = []
    print("\n-- JSON_METADATA ---------------------------------------------")
    for f in filters:
        print("  %-30s %-20s ds %d.%-18s inScope=%2d excluded=%2d"
              % (f["id"], ascii(f["name"]), f["targets"][0]["datasetId"],
                 f["targets"][0]["column"]["name"], len(f["chartsInScope"]),
                 len(f["scope"]["excluded"])))
    print("  label_colors: %d keys | chart_configuration: %d | color_scheme_domain[0]=%s"
          % (len(LABEL_COLORS), len(newcc), jm["color_scheme_domain"][:1]))

    # ---- css ----
    css = st["css6"]
    for old, new, n in CSS_SUBS:
        expect(css.count(old) == n, "css census drifted for %r" % old[:40])
        css = css.replace(old, new)
    check_css(css)
    print("  css: %d chars, markers %s, ink %s" % (len(css), CSS_MARKERS, FJL_RED))

    # ---- dashboard row ----
    d6 = st["dash6"]
    dash_uuid = uuidlib.uuid4()
    drow = dict(d6)
    drow.update({
        "id": dash_id, "dashboard_title": DASH_TITLE, "slug": DASH_SLUG,
        "position_json": json.dumps(pos),
        "json_metadata": json.dumps(jm), "css": css,
        "published": 1, "uuid": dash_uuid.bytes, "created_on": now, "changed_on": now,
        "created_by_fk": 1, "changed_by_fk": 1, "description": None,
    })
    insert_row(cur, "dashboards", drow)
    created["dashboards"].append(dash_id)
    for (uid,) in cur.execute("SELECT user_id FROM dashboard_user WHERE dashboard_id=?",
                              (SRC_DASH,)).fetchall():
        created["dashboard_user"].append(
            insert_row(cur, "dashboard_user", {"user_id": uid, "dashboard_id": dash_id}))
    for (rid,) in cur.execute("SELECT role_id FROM dashboard_roles WHERE dashboard_id=?",
                              (SRC_DASH,)).fetchall():
        created["dashboard_roles"].append(
            insert_row(cur, "dashboard_roles", {"role_id": rid, "dashboard_id": dash_id}))
    for key, _src, _d, _t in PLAN:
        created["dashboard_slices"].append(insert_row(
            cur, "dashboard_slices", {"dashboard_id": dash_id, "slice_id": slice_ids[key]}))
    emb_uuid = uuidlib.uuid4()
    insert_row(cur, "embedded_dashboards", {
        "created_on": now, "changed_on": now, "allow_domain_list": st["allow_domain_list"],
        "uuid": emb_uuid.bytes, "dashboard_id": dash_id, "changed_by_fk": 1, "created_by_fk": 1})
    created["embedded_dashboards"].append(emb_uuid.bytes.hex())
    print("\n-- DASHBOARD -------------------------------------------------")
    print("  %d %r slug=%s published=1 owners=%d roles=%d dashboard_slices=%d"
          % (dash_id, DASH_TITLE, DASH_SLUG, len(created["dashboard_user"]),
             len(created["dashboard_roles"]), len(created["dashboard_slices"])))
    expect(guard.denied == [], "authorizer denied: %s" % guard.denied)
    return {
        "dash_id": dash_id, "dash_uuid": str(dash_uuid), "embedded_uuid": str(emb_uuid),
        "ds_ids": ds_ids, "slice_ids": slice_ids, "created": created,
        "filters": {f["id"]: f["chartsInScope"] for f in filters},
    }


def _wm_source_ids():
    return {s for s, v in EXPECTED_SRC_SLICES.items() if v[2] in (32, 33, 37)}


def _keys_in_layout_order(order, slice_ids):
    inv = {v: k for k, v in slice_ids.items()}
    return [inv[s] for s in order]


def check_css(css):
    low = css.lower()
    for bad in ("wm-embed", "wm-tab-ink", "wmtopnav", WM_RED.lower(), "dash 6 only", "winair"):
        expect(bad not in low, "css still contains %r" % bad)
    for m in CSS_MARKERS:
        expect(css.count("/* ==== %s" % m) == 1 and css.count("/* ==== end %s ==== */" % m) == 1,
               "css marker %s not exactly once" % m)
    expect(css.count("background: %s !important;" % FJL_RED) == 1, "ink %s missing" % FJL_RED)
    for m in ("FJL-EMBED-HIDE-FILTERBAR v1", "FJL-EMBED-HIDE-TOPTABS v1"):
        block = css[css.index("/* ==== %s" % m):css.index("/* ==== end %s ==== */" % m)]
        body = block[block.index("*/") + 2:]          # skip the header comment
        rules = [r.strip() for r in body.split("}") if "{" in r]
        selectors = []
        for r in rules:
            # the gate itself contains '{"dashboard_id"', so the declaration
            # block is opened by the LAST brace of the chunk, not the first
            sel = r.rsplit("{", 1)[0]
            sel = "\n".join(l for l in sel.splitlines() if not l.strip().startswith("/*")
                            and not l.strip().endswith("*/")).strip()
            selectors.append(sel)
        expect(selectors and all(s.startswith(EMBED_GATE) for s in selectors),
               "%s has a rule that is NOT gated to the embedded view: %s" % (m, selectors))
    expect("#TABS-fjlTopNav > .ant-tabs-nav" in css, "top-tab hide rule missing")


# ---------------------------------------------------------------------------
# verification (re-read from the DB)
# ---------------------------------------------------------------------------

def verify_created(cur, ctx):
    print("\n-- VERIFICATION (re-read) ------------------------------------")
    dash_id, ds_ids, slice_ids = ctx["dash_id"], ctx["ds_ids"], ctx["slice_ids"]
    probs = []
    d = fetch_row(cur, "dashboards", dash_id)
    if uuid_str(d["uuid"]) != ctx["dash_uuid"]:
        probs.append("dashboard uuid mismatch")
    if d["published"] != 1:
        probs.append("not published")
    pos = json.loads(d["position_json"])
    jm = json.loads(d["json_metadata"])
    if validate_layout(pos):
        probs.append("layout: %s" % validate_layout(pos))
    if pos["GRID_ID"]["children"] != ["TABS-fjlTopNav"]:
        probs.append("TABS-fjlTopNav is not the only GRID child")
    labels = [pos[t]["meta"]["text"] for t in pos["TABS-fjlTopNav"]["children"]]
    if labels != [n[1] for n in NAV]:
        probs.append("nav labels %s" % labels)
    links = sorted(r[0] for r in cur.execute(
        "SELECT slice_id FROM dashboard_slices WHERE dashboard_id=?", (dash_id,)))
    if links != sorted(slice_ids.values()):
        probs.append("dashboard_slices %s" % links)
    charted = {}
    for n in pos.values():
        if isinstance(n, dict) and n.get("type") == "CHART":
            charted[n["meta"]["chartId"]] = n["meta"]["uuid"]
    for sid in slice_ids.values():
        r = cur.execute("SELECT uuid, params, query_context, datasource_id FROM slices WHERE id=?",
                        (sid,)).fetchone()
        if r is None:
            probs.append("slice %d missing" % sid)
            continue
        if charted.get(sid) != uuid_str(r[0]):
            probs.append("layout uuid for slice %d" % sid)
        p, q = json.loads(r[1]), json.loads(r[2])
        if p.get("dashboards") != [dash_id] or p.get("slice_id") != sid:
            probs.append("slice %d params dashboards/slice_id" % sid)
        if q["form_data"].get("slice_id") != sid or q["datasource"]["id"] != r[3]:
            probs.append("slice %d query_context slice_id/datasource" % sid)
        if "label_colors" in p and p["label_colors"] != LABEL_COLORS:
            probs.append("slice %d params label_colors" % sid)
    nf = jm.get("native_filter_configuration") or []
    if [f["id"] for f in nf] != [f[0] for f in FILTERS]:
        probs.append("filter ids/order %s" % [f["id"] for f in nf])
    all_ids = set(slice_ids.values())
    for f in nf:
        cis, exc = set(f["chartsInScope"]), set(f["scope"]["excluded"])
        if cis & exc or (cis | exc) != all_ids:
            probs.append("filter %s: chartsInScope/excluded not a partition" % f["id"])
        if cis != set(ctx["filters"][f["id"]]):
            probs.append("filter %s scope != plan" % f["id"])
        if f["targets"][0]["datasetId"] not in ds_ids.values():
            probs.append("filter %s targets foreign dataset" % f["id"])
    if jm.get("label_colors") != LABEL_COLORS:
        probs.append("dashboard label_colors")
    try:
        check_css(d["css"])
    except RuntimeError as e:
        probs.append(str(e))
    emb = cur.execute("SELECT uuid, allow_domain_list FROM embedded_dashboards WHERE dashboard_id=?",
                      (dash_id,)).fetchall()
    if len(emb) != 1 or uuid_str(emb[0][0]) != ctx["embedded_uuid"]:
        probs.append("embedded row")
    for key, name in (("fares", FARES), ("recos", RECOS)):
        r = cur.execute("SELECT id, sql FROM tables WHERE table_name=?", (name,)).fetchone()
        if not r or r[0] != ds_ids[key]:
            probs.append("dataset %s" % name)
        cols = [x[0] for x in cur.execute(
            "SELECT column_name FROM table_columns WHERE table_id=? ORDER BY id", (ds_ids[key],))]
        if cols != (FARES_COLS if key == "fares" else RECOS_COLS):
            probs.append("dataset %s columns %s" % (name, cols))
    if probs:
        raise RuntimeError("POST-PLAN VERIFICATION FAILED: %s" % probs)
    print("  dashboard (published, layout, TABS-fjlTopNav sole grid child), 15 slices")
    print("  (uuid, params/query_context ids, label_colors), 8 filters (partitioned scopes),")
    print("  css markers + embed gating, embedded row, 2 datasets + columns: ALL OK")


def print_summary(ctx):
    print("\n=== FJL DASHBOARD ===")
    print("dashboard id     %d" % ctx["dash_id"])
    print("dashboard uuid   %s" % ctx["dash_uuid"])
    print("embedded uuid    %s" % ctx["embedded_uuid"])
    print("datasets         %s" % json.dumps({FARES: ctx["ds_ids"]["fares"], RECOS: ctx["ds_ids"]["recos"]}))
    print("slices           %s" % json.dumps(ctx["slice_ids"]))
    print("filters          %s" % [f[0] for f in FILTERS])


# ---------------------------------------------------------------------------
# backups
# ---------------------------------------------------------------------------

def export_meta(cur, dash_ids=(FJL_LEGACY_DASH, SRC_DASH), purpose=None):
    out = {"exported_at_ist": _ist_stamp(), "script": "fjl_dash10_provision.py",
           "purpose": purpose or "copy of dashboards 2 and 6 taken before dashboard 10 was created",
           "dashboards": {}}
    for did in dash_ids:
        d = {k: jsonable(v) for k, v in fetch_row(cur, "dashboards", did).items()}
        d["uuid_str"] = uuid_str(bytes.fromhex(d["uuid"])) if isinstance(d["uuid"], str) else None
        links = [r[0] for r in cur.execute(
            "SELECT slice_id FROM dashboard_slices WHERE dashboard_id=? ORDER BY slice_id", (did,))]
        slices = [{k: jsonable(v) for k, v in fetch_row(cur, "slices", s).items()} for s in links]
        ds = sorted({s["datasource_id"] for s in slices})
        datasets = [{k: jsonable(v) for k, v in fetch_row(cur, "tables", t).items()} for t in ds]
        emb = [{"uuid": jsonable(u), "allow_domain_list": a} for u, a in cur.execute(
            "SELECT uuid, allow_domain_list FROM embedded_dashboards WHERE dashboard_id=?", (did,))]
        out["dashboards"][str(did)] = {"dashboard": d, "dashboard_slices": links,
                                      "slices": slices, "datasets": datasets, "embedded": emb}
    return out


def take_backups(con, tag, dash_ids=(FJL_LEGACY_DASH, SRC_DASH), purpose=None):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = _ist_stamp()
    bak = os.path.join(BACKUP_DIR, "superset.db.bak.%s_IST.%s" % (stamp, tag))
    dst = sqlite3.connect(bak)
    try:
        con.backup(dst)
    finally:
        dst.close()
    meta = export_meta(con.cursor(), dash_ids, purpose)
    mpath = os.path.join(BACKUP_DIR, "%s_meta.%s_IST.%s.json" % (
        "_".join("dash%d" % d for d in dash_ids), stamp, tag))
    with open(mpath, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    print("full DB backup : %s (%d bytes)" % (bak, os.path.getsize(bak)))
    print("dashboard JSON : %s (%d bytes)" % (mpath, os.path.getsize(mpath)))
    return bak, mpath


# ---------------------------------------------------------------------------
# modes
# ---------------------------------------------------------------------------

def open_ro():
    return sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=30)


def show():
    con = open_ro()
    cur = con.cursor()
    try:
        print("=== fjl_dash10_provision --show (read-only) ===")
        if backup_exists(cur):
            print("%s EXISTS -- already applied. Use --verify / --revert." % BACKUP_TABLE)
            rows = list(cur.execute("SELECT kind, ref, substr(payload, 1, 400) FROM %s "
                                    "WHERE kind IN ('meta')" % BACKUP_TABLE))
            for r in rows:
                print(" ", r)
            return 0
        st = preflight(cur)
        print("preflight: dash 6 / WM slices / FJL slices / datasets match the survey (0 drift)")
        print("max ids: tables=%d slices=%d dashboards=%d" % tuple(
            cur.execute("SELECT max(id) FROM %s" % t).fetchone()[0]
            for t in ("tables", "slices", "dashboards")))
        synced = sync_columns(st["database_id"])
        for name, cols in synced.items():
            print("column sync %s: %s" % (name, ", ".join(
                "%s:%s%s" % (c["column_name"], c["type"], "*" if c["is_dttm"] else "") for c in cols)))
        print("label_colors: %d keys" % len(LABEL_COLORS))
        print("run --dry-run for the full rehearsal against an in-memory copy")
        return 0
    finally:
        con.close()


def dry_run():
    src = open_ro()
    mem = sqlite3.connect(":memory:", isolation_level=None)
    try:
        src.backup(mem)
    finally:
        src.close()
    cur = mem.cursor()
    guard = _Guard()
    try:
        print("=== fjl_dash10_provision --dry-run (in-memory copy; live DB opened read-only) ===")
        st = preflight(cur)
        print("preflight: 0 drift")
        synced = sync_columns(st["database_id"])
        before = row_digests(cur)
        mem.set_authorizer(guard)
        cur.execute("BEGIN IMMEDIATE")
        guard.phase = "marker"
        cur.execute("CREATE TABLE %s (kind TEXT, ref TEXT, payload TEXT)" % BACKUP_TABLE)
        guard.phase = "plan"
        ctx = plan(cur, st, synced, guard)
        guard.phase = "ro"
        cur.execute("COMMIT")
        # NB: never set_authorizer(None) on Python 3.9 -- it denies everything;
        # phase 'ro' keeps reads open and writes shut.
        verify_created(cur, ctx)
        unchanged, problems = compare_digests(before, row_digests(cur), ctx["created"], True)
        expect(not problems, "digest comparison: %s" % problems[:10])
        print("  byte-identical: %d pre-existing protected rows unchanged, 0 changed" % unchanged)
        # prove the guard bites: an UPDATE of an existing row must be refused
        guard.phase = "plan"
        try:
            cur.execute("UPDATE dashboards SET css=css WHERE id=?", (SRC_DASH,))
            raise RuntimeError("authorizer did NOT refuse an UPDATE")
        except sqlite3.DatabaseError as e:
            print("  guard check: UPDATE dashboards refused (%s)" % e)
        try:
            cur.execute("DELETE FROM slices WHERE id=?", (109,))
            raise RuntimeError("authorizer did NOT refuse a DELETE")
        except sqlite3.DatabaseError as e:
            print("  guard check: DELETE slices refused (%s)" % e)
        guard.denied = []
        print_summary(ctx)
        print("\nDRY-RUN COMPLETE: plan executed + verified on the in-memory copy;")
        print("the live superset.db was never opened for writing.")
        return 0
    finally:
        mem.close()


def backup_only():
    con = open_ro()
    try:
        print("=== fjl_dash10_provision --backup (read-only on superset.db) ===")
        take_backups(con, "fjldash10")
        return 0
    finally:
        con.close()


def apply_():
    # read-only preparation first: keeps the write lock to well under a second
    ro = open_ro()
    try:
        st0 = preflight(ro.cursor())
    finally:
        ro.close()
    synced = sync_columns(st0["database_id"])

    con = sqlite3.connect(DB, isolation_level=None, timeout=30)
    cur = con.cursor()
    guard = _Guard()
    try:
        bak, mpath = take_backups(con, "fjldash10")
        con.set_authorizer(guard)
        cur.execute("BEGIN IMMEDIATE")
        st = preflight(cur)
        print("preflight (under write lock): 0 drift")
        before = row_digests(cur)
        guard.phase = "marker"
        cur.execute("CREATE TABLE %s (kind TEXT, ref TEXT, payload TEXT)" % BACKUP_TABLE)
        guard.phase = "plan"
        ctx = plan(cur, st, synced, guard)
        cur.execute("INSERT INTO %s VALUES (?,?,?)" % BACKUP_TABLE,
                    ("created", "ids", json.dumps(ctx["created"])))
        cur.execute("INSERT INTO %s VALUES (?,?,?)" % BACKUP_TABLE,
                    ("prehash", "row_digests", json.dumps(before)))
        cur.execute("INSERT INTO %s VALUES (?,?,?)" % BACKUP_TABLE, ("meta", "ctx", json.dumps({
            "applied_at_ist": _ist_stamp(), "script": "fjl_dash10_provision.py",
            "db_backup": bak, "meta_backup": mpath, "dash_id": ctx["dash_id"],
            "dash_uuid": ctx["dash_uuid"], "embedded_uuid": ctx["embedded_uuid"],
            "ds_ids": ctx["ds_ids"], "slice_ids": ctx["slice_ids"], "filters": ctx["filters"]})))
        guard.phase = "ro"
        verify_created(cur, ctx)
        unchanged, problems = compare_digests(before, row_digests(cur), ctx["created"], True)
        expect(not problems, "digest comparison: %s" % problems[:10])
        expect(guard.denied == [], "authorizer denied: %s" % guard.denied)
        cur.execute("COMMIT")
        print("\nCOMMITTED. byte-identical: %d pre-existing protected rows unchanged." % unchanged)
        print_summary(ctx)
        print("\nRevert with --revert; nuclear option: %s" % bak)
        return 0
    except Exception:
        try:
            cur.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()


def _load_marker(cur):
    expect(backup_exists(cur), "no %s -- nothing applied" % BACKUP_TABLE)
    rows = {}
    for kind, ref, payload in cur.execute("SELECT kind, ref, payload FROM %s" % BACKUP_TABLE):
        rows[kind] = json.loads(payload)
    return rows


def verify_mode():
    con = open_ro()
    cur = con.cursor()
    try:
        print("=== fjl_dash10_provision --verify (read-only) ===")
        m = _load_marker(cur)
        ctx = dict(m["meta"])
        ctx["created"] = m["created"]
        verify_created(cur, ctx)
        unchanged, problems = compare_digests(m["prehash"], row_digests(cur), m["created"], True)
        if problems:
            print("  DIGEST PROBLEMS (%d): %s" % (len(problems), problems[:20]))
            return 1
        print("  byte-identical: %d pre-existing protected rows unchanged since --apply; "
              "new rows = exactly the created set" % unchanged)
        print_summary(ctx)
        return 0
    finally:
        con.close()


# Rows that point at a created object. If one of them was NOT created by
# --apply (another writer added it later), deleting only the recorded rows
# would leave it dangling -> --revert refuses. (table, key, where, binds)
REF_CHECKS = [
    ("dashboard_slices", "id", "dashboard_id = ?", "dash"),
    ("dashboard_slices", "id", "slice_id IN (%s)", "slices"),
    ("dashboard_user", "id", "dashboard_id = ?", "dash"),
    ("dashboard_roles", "id", "dashboard_id = ?", "dash"),
    ("embedded_dashboards", "uuid", "dashboard_id = ?", "dash"),
    ("slice_user", "id", "slice_id IN (%s)", "slices"),
    ("slices", "id", "datasource_type = 'table' AND datasource_id IN (%s)", "tables"),
    ("table_columns", "id", "table_id IN (%s)", "tables"),
    ("sql_metrics", "id", "table_id IN (%s)", "tables"),
    ("sqlatable_user", "id", "table_id IN (%s)", "tables"),
    ("report_schedule", "id", "dashboard_id = ?", "dash"),
    ("report_schedule", "id", "chart_id IN (%s)", "slices"),
    ("rls_filter_tables", "id", "table_id IN (%s)", "tables"),
]
# Harmless pointers (a favourite star, a tag): reported, never blocking.
NOTE_CHECKS = [
    ("favstar", "id", "class_name = 'Dashboard' AND obj_id = ?", "dash"),
    ("favstar", "id", "class_name = 'slice' AND obj_id IN (%s)", "slices"),
    ("tagged_object", "id", "object_type = 'dashboard' AND object_id = ?", "dash"),
    ("tagged_object", "id", "object_type = 'chart' AND object_id IN (%s)", "slices"),
    ("tagged_object", "id", "object_type = 'dataset' AND object_id IN (%s)", "tables"),
]


def _unrecorded_refs(cur, created, dash_id, checks):
    """Rows matching `checks` that the marker does NOT record as created."""
    mine = {t: {str(k).lower() for k in v} for t, v in created.items()}
    bind = {"dash": [dash_id],
            "slices": [int(x) for x in created.get("slices", [])],
            "tables": [int(x) for x in created.get("tables", [])]}
    found = []
    for table, key, where, kind in checks:
        args = bind[kind]
        if not args or cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                   (table,)).fetchone() is None:
            continue
        if "%s" in where:
            where = where % ",".join("?" * len(args))
        for (k,) in cur.execute('SELECT "%s" FROM "%s" WHERE %s' % (key, table, where), args):
            k = k.hex() if isinstance(k, (bytes, bytearray)) else str(k)
            if k.lower() not in mine.get(table, set()):
                found.append("%s %s=%s" % (table, key, k))
    return sorted(set(found))


def _refuse_if_referenced(cur, created, dash_id):
    notes = _unrecorded_refs(cur, created, dash_id, NOTE_CHECKS)
    if notes:
        print("  note (left as they are, harmless): %s" % notes)
    foreign = _unrecorded_refs(cur, created, dash_id, REF_CHECKS)
    expect(not foreign,
           "%d row(s) that --apply did NOT create reference the FJL dashboard / its slices / "
           "its datasets: %s. --revert deletes only what --apply created, so these would be left "
           "dangling (and inherited by a later --apply). Remove them first -- e.g. take the chart "
           "off the dashboard in Superset -- or restore a .bak; nothing was deleted."
           % (len(foreign), foreign))


def revert():
    con = sqlite3.connect(DB, isolation_level=None, timeout=30)
    cur = con.cursor()
    guard = _Guard()
    try:
        m = _load_marker(cur)
        created = m["created"]
        dash_id = m["meta"]["dash_id"]
        _refuse_if_referenced(cur, created, dash_id)      # fail fast, before any backup
        # A revert is a write: timestamped IST copy first, as --apply does.
        take_backups(con, "fjldash10revert", (FJL_LEGACY_DASH, SRC_DASH, dash_id),
                     "copy of dashboards 2, 6 and %d taken before --revert removed %d"
                     % (dash_id, dash_id))
        con.set_authorizer(guard)
        cur.execute("BEGIN IMMEDIATE")
        _refuse_if_referenced(cur, created, dash_id)      # again, under the write lock
        guard.phase = "revert"
        order = [("dashboard_slices", "id"), ("embedded_dashboards", "uuid"),
                 ("dashboard_user", "id"), ("dashboard_roles", "id"), ("slice_user", "id"),
                 ("slices", "id"), ("table_columns", "id"), ("sql_metrics", "id"),
                 ("sqlatable_user", "id"), ("tables", "id"), ("dashboards", "id")]
        for table, pk in order:
            for key in created.get(table, []):
                if pk == "uuid":
                    cur.execute("DELETE FROM %s WHERE hex(uuid)=? AND dashboard_id=?" % table,
                                (key.upper(), m["meta"]["dash_id"]))
                else:
                    cur.execute("DELETE FROM %s WHERE id=?" % table, (key,))
                expect(cur.rowcount == 1, "%s %s: deleted %d rows" % (table, key, cur.rowcount))
            print("  deleted %-20s %d" % (table, len(created.get(table, []))))
        guard.phase = "ro"
        unchanged, problems = compare_digests(m["prehash"], row_digests(cur), created, False)
        if problems:
            print("  WARNING (rows we never touched changed since --apply): %s" % problems[:20])
        else:
            print("  byte-identical to pre-apply: %d protected rows" % unchanged)
        guard.phase = "revert"
        cur.execute("DROP TABLE %s" % BACKUP_TABLE)
        guard.phase = "ro"
        expect(guard.denied == [], "authorizer denied: %s" % guard.denied)
        cur.execute("COMMIT")
        print("REVERTED (marker dropped; .bak files kept in %s)." % BACKUP_DIR)
        return 0
    except Exception:
        try:
            cur.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()


# ---------------------------------------------------------------------------
# --check-charts: every chart through the REST API with a guest token file
# ---------------------------------------------------------------------------

def _census_body(ds_id, slice_id, dash_id, column):
    return {
        "datasource": {"id": ds_id, "type": "table"},
        "force": True,
        "form_data": {"slice_id": slice_id, "dashboardId": dash_id,
                      "datasource": "%d__table" % ds_id, "viz_type": "table"},
        "queries": [{
            "columns": [column],
            "metrics": [_sql_metric("COUNT(*)", "n", "metric_fjl_census_n")],
            "filters": [], "extras": {"having": "", "where": ""}, "orderby": [],
            "annotation_layers": [], "row_limit": 1000, "series_limit": 0,
            "order_desc": True, "url_params": {}, "custom_params": {}, "custom_form_data": {},
        }],
        "result_format": "json", "result_type": "full",
    }


def check_charts(token_file, want_currency, want_cap_date):
    import requests
    with open(token_file, encoding="utf-8") as fh:
        token = fh.read().strip()
    expect(token, "token file is empty")
    con = open_ro()
    cur = con.cursor()
    try:
        m = _load_marker(cur)
        meta = m["meta"]
        dash_id = meta["dash_id"]
        cur_col = dict(CURRENCY_COLUMN)
        cur_col[meta["ds_ids"]["fares"]] = "currency"
        cur_col[meta["ds_ids"]["recos"]] = "currency"
        pos = json.loads(fetch_row(cur, "dashboards", dash_id)["position_json"])
        order = layout_chart_order(pos)
        hdr = {"X-GuestToken": token, "Content-Type": "application/json"}
        fails = []
        print("=== --check-charts dash %d (expect currency=%s cap_date=%s) ===" % (
            dash_id, want_currency or "-", want_cap_date or "-"))
        print("  %-4s %-48s %-24s %-7s %-6s %-22s %s" % ("id", "slice", "viz", "status", "rows",
                                                       "currencies(rows)", "cap_dates"))
        for sid in order:
            name, viz, qc_s, ds_id = cur.execute(
                "SELECT slice_name, viz_type, query_context, datasource_id FROM slices WHERE id=?",
                (sid,)).fetchone()
            qc = json.loads(qc_s)
            qc.setdefault("form_data", {})["dashboardId"] = dash_id
            qc["force"] = True
            qc["result_format"] = "json"
            qc["result_type"] = "full"
            r = requests.post("%s/api/v1/chart/data" % SUPERSET, headers=hdr,
                              data=json.dumps(qc), timeout=180)
            rows = "-"
            if r.status_code == 200:
                rows = sum(q.get("rowcount", 0) for q in r.json()["result"])
                if not rows:
                    fails.append("slice %d returned 0 rows" % sid)
            else:
                fails.append("slice %d HTTP %d %s" % (sid, r.status_code, r.text[:160]))
            cens = {}
            rc = requests.post("%s/api/v1/chart/data" % SUPERSET, headers=hdr, timeout=180,
                               data=json.dumps(_census_body(ds_id, sid, dash_id, cur_col[ds_id])))
            if rc.status_code == 200:
                for row in rc.json()["result"][0]["data"]:
                    cens[row[cur_col[ds_id]]] = row["n"]
            else:
                fails.append("slice %d currency census HTTP %d %s" % (sid, rc.status_code, rc.text[:160]))
            if len(cens) != 1:
                fails.append("slice %d can see %d currencies: %s" % (sid, len(cens), cens))
            elif want_currency and list(cens) != [want_currency]:
                fails.append("slice %d sees %s, expected %s" % (sid, list(cens), want_currency))
            dates = {}
            rd = requests.post("%s/api/v1/chart/data" % SUPERSET, headers=hdr, timeout=180,
                               data=json.dumps(_census_body(ds_id, sid, dash_id, "cap_date")))
            if rd.status_code == 200:
                for row in rd.json()["result"][0]["data"]:
                    dates[str(row["cap_date"])] = row["n"]
            else:
                fails.append("slice %d cap_date census HTTP %d" % (sid, rd.status_code))
            if want_cap_date:
                ok_dates = [d for d in dates if str(d).startswith(want_cap_date)
                            or _epoch_ms_is(d, want_cap_date)]
                if len(dates) != 1 or len(ok_dates) != 1:
                    fails.append("slice %d cap_dates %s != [%s]" % (sid, sorted(dates)[:5], want_cap_date))
            date_s = ("%d dates" % len(dates)) if len(dates) != 1 else _fmt_date(list(dates)[0])
            print("  %-4d %-48s %-24s %-7s %-6s %-22s %s" % (
                sid, ascii(name)[:48], viz, r.status_code, rows,
                ",".join("%s(%s)" % (k, v) for k, v in cens.items()), date_s))
        print()
        if fails:
            print("FAIL (%d):" % len(fails))
            for f in fails:
                print("  " + f)
            return 1
        print("PASS: %d charts return data; every chart sees exactly ONE currency%s"
              % (len(order), (" (%s)" % want_currency) if want_currency else ""))
        return 0
    finally:
        con.close()


def _epoch_ms_is(v, ymd):
    try:
        d = datetime.datetime.utcfromtimestamp(int(float(v)) / 1000.0).strftime("%Y-%m-%d")
        return d == ymd
    except (TypeError, ValueError, OverflowError):
        return False


def _fmt_date(v):
    try:
        return datetime.datetime.utcfromtimestamp(int(float(v)) / 1000.0).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError):
        return str(v)


def main():
    ap = argparse.ArgumentParser(description="Provision Superset dashboard 10 (FJL, WinAir layout)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--backup", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--verify", action="store_true")
    g.add_argument("--revert", action="store_true")
    g.add_argument("--check-charts", metavar="TOKEN_FILE")
    ap.add_argument("--currency", choices=["NOK", "DKK", "EUR"])
    ap.add_argument("--cap-date")
    args = ap.parse_args()
    if args.show:
        return show()
    if args.dry_run:
        return dry_run()
    if args.backup:
        return backup_only()
    if args.apply:
        return apply_()
    if args.verify:
        return verify_mode()
    if args.revert:
        return revert()
    return check_charts(args.check_charts, args.currency, args.cap_date)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        print("fjl_dash10_provision FAILED (no partial state committed): %s: %s"
              % (type(e).__name__, e))
        sys.exit(1)

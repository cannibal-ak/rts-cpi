"""Ferry Latest Prices: GET /api/v1/cfl/price-points and /price-points/history.

FJL's twin of the airline price-point endpoints, served from
vw_cfl_fjl_fares. Driven through a TestClient on a bare FastAPI app that
mounts only the cfl router, so the HTTP layer runs for real: query parsing,
status codes and response_model serialisation. The last one matters most:
the ferry fields exist only on the CflPricePointOut subclass, and a response
model naming the airline PricePointOut would strip them without a sound. A
direct handler call (the convention elsewhere in tests/routers) cannot see
that.

Dependency overrides stand in for the JWT and the RLS session: get_tenant_db
hands the endpoint conftest's transactional ``db_session`` (the superuser
test engine, which sees every row just as the view's superuser owner does),
and get_user_identity / get_user_roles pick the caller.

Fixture rows go straight into cfl_cpi_snapshot through the ORM model (a
drift guard, as in test_price_points_availability.py) under keys no real row
can collide with: tenant_code 'FJL', cap_dates in 1999, and FAKE ports
("Testport A", "Testport B", "Testport 1".."Testport 5") that no FJL route
uses. Nothing is ever committed: conftest rolls the outer transaction back in
a finally, so the rows vanish even when a test fails, and the process-wide
port cache is cleared around every test so a fake port cannot outlive its
rows.

Run ONLY this file (the full suite has known-unrelated failures):
    pytest tests/routers/test_cfl_price_points.py -q
"""

import uuid
from datetime import date, time, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.cache import invalidate
from app.core.deps import get_tenant_db, get_user_identity, get_user_roles
from app.models.cfl import CflCpiSnapshot
from app.routers import airline, cfl
from app.schemas.airline import PricePointOut, PricePointsResponse
from app.schemas.cfl_prices import CflPricePointOut, CflPricePointsResponse

POINTS = "/api/v1/cfl/price-points"
HISTORY = "/api/v1/cfl/price-points/history"

CAP_DATE = date(1999, 1, 1)
DAY = timedelta(days=1)
DEP_DATE = CAP_DATE + 10 * DAY
PORT_A = "Testport A"
PORT_B = "Testport B"
ROUTE = f"{PORT_A}-{PORT_B}"

# Point-of-sale URLs exactly as the feed writes them; the view derives
# operator, role, market and currency from these.
SOURCES = {
    ("Fjord Line", "NOK"): "https://www.fjordline.com/nb",
    ("Fjord Line", "DKK"): "https://www.fjordline.com/dk",
    ("Fjord Line", "EUR"): "https://www.fjordline.com/de",
    ("Color Line", "NOK"): "https://www.colorline.no/",
    ("Color Line", "DKK"): "https://www.colorline.dk/",
    ("Color Line", "EUR"): "https://www.colorline.de/",
}
# One sailing as all three points of sale quote it: (total, pax, vehicle),
# real 2026-05-22 magnitudes. Never FX-related — three independent prices.
FARES = {"NOK": (1410, 210, 1200), "DKK": (1272, 171, 1101), "EUR": (172, 23, 149)}
POS = {"NOK": "NO", "DKK": "DK", "EUR": "DE"}

# The exact JSON shape of one ferry point: PricePointOut's fields plus the
# nine ferry extras. Pinned because the web client is typed against it.
AIRLINE_POINT_KEYS = {
    "airline", "role", "flt_num", "market", "origin", "destination", "dep_date",
    "dep_time", "arr_time", "duration_min", "stops", "via", "trip_type",
    "cab_code", "cab_name", "bkg_class", "ff_code", "equip_code", "seats",
    "curr", "base_fare", "tax", "yq", "yr", "tot_fare", "cap_date", "cap_time",
    "dbd",
}
FERRY_POINT_KEYS = {
    "ship", "product", "pax_fare", "veh_fare", "cab_fare", "num_pax",
    "veh_size", "cabin_desc", "pos_market",
}


# ── Fixtures and helpers ─────────────────────────────────────────────────────

@pytest.fixture
def fjl_tenant_id(db_session):
    """The Fjord Line tenant UUID — the NOT NULL FK every fixture row needs."""
    tid = db_session.execute(text("SELECT id FROM tenant WHERE slug = 'fjl'")).scalar()
    if tid is None:
        pytest.skip("Fjord Line tenant (slug='fjl') not present in DB")
    return tid


class _Api:
    """A TestClient plus the caller it speaks as and the session it reads."""

    def __init__(self, client: TestClient, db, caller: dict):
        self._client = client
        self._db = db
        self._caller = caller

    def as_user(self, identity: str, roles=("TENANT_ADMIN",)) -> "_Api":
        self._caller["identity"] = identity
        self._caller["roles"] = list(roles)
        return self

    def get(self, path: str, **params):
        # Seeded ORM rows must reach the DB before the endpoint's raw SQL
        # (the session does not autoflush). None means "leave the param out".
        self._db.flush()
        return self._client.get(path, params={k: v for k, v in params.items() if v is not None})

    def points(self, expect: int = 200, **params):
        params.setdefault("routes", ROUTE)
        # Always pinned to the fixture capture unless a test says otherwise:
        # left unset it pins the real newest capture and sees no fixtures.
        params.setdefault("cap_date", CAP_DATE.isoformat())
        resp = self.get(POINTS, **params)
        assert resp.status_code == expect, resp.text
        return resp.json()

    def history(self, expect: int = 200, **params):
        params.setdefault("origin", PORT_A)
        params.setdefault("destination", PORT_B)
        params.setdefault("airline", "Color Line")
        params.setdefault("dep_date", DEP_DATE.isoformat())
        resp = self.get(HISTORY, **params)
        assert resp.status_code == expect, resp.text
        return resp.json()


@pytest.fixture
def api(db_session):
    """The cfl router on a bare app, reading the test transaction as FJL."""
    invalidate("cfl_fjl_ports")
    app = FastAPI()
    app.include_router(cfl.router)
    caller = {"identity": "FJL", "roles": ["TENANT_ADMIN"]}
    app.dependency_overrides[get_tenant_db] = lambda: db_session
    app.dependency_overrides[get_user_identity] = lambda: caller["identity"]
    app.dependency_overrides[get_user_roles] = lambda: caller["roles"]
    try:
        yield _Api(TestClient(app), db_session, caller)
    finally:
        invalidate("cfl_fjl_ports")


def _seed(db, tenant_id, operator="Fjord Line", currency="NOK", **overrides):
    """One cfl_cpi_snapshot row with every NOT NULL column filled; overrides win.

    The default is an ordinary priced Fjord Line crossing on the NO site:
    Testport A -> Testport B, departing DEP_DATE 09:00, arriving 11:25.
    """
    total, pax, veh = FARES[currency]
    values = dict(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        tenant_code="FJL",
        business_type="CRUISE_FERRY",
        data_owner="FJL",
        cap_date=CAP_DATE,
        cap_time=time(3, 30),
        trip_type="One-way",
        source=SOURCES[(operator, currency)],
        org=PORT_A,
        dest=PORT_B,
        out_dep_date=DEP_DATE,
        out_dep_time=time(9, 0),
        out_arr_date=DEP_DATE,
        out_arr_time=time(11, 25),
        prod_family="ESTD",
        out_equip_name="Test Ship",
        out_cab_type="Standardsete",
        total_fare=total,
        out_per_pax_fare=pax,
        out_veh_fare=veh,
        out_cab_fare=0,
        out_taxes=0,
        out_num_pax=1,
        veh_size="5",
        curr_code=currency,
        out_avail="O",
    )
    values.update(overrides)
    # Seeding through the ORM model doubles as a drift guard: if the model
    # ever disagrees with the live table, this INSERT fails loudly.
    db.add(CflCpiSnapshot(**values))


def _sailing(db, tenant_id, operator="Fjord Line", bump=0, **overrides):
    """One sailing quoted by all three points of sale (three rows).

    `bump` raises every currency's total (via the vehicle component) so two
    captures of the same sailing carry distinguishable fares.
    """
    for currency, (total, pax, veh) in FARES.items():
        _seed(db, tenant_id, operator=operator, currency=currency,
              total_fare=total + bump, out_veh_fare=veh + bump, **overrides)


# ── Currency isolation ───────────────────────────────────────────────────────

@pytest.mark.parametrize("requested, expected", [
    ("NOK", "NOK"), ("DKK", "DKK"), ("EUR", "EUR"), ("dkk", "DKK"), (" eur ", "EUR"),
])
def test_only_the_requested_currency_is_returned(api, db_session, fjl_tenant_id, requested, expected):
    """Three POS rows per sailing; only the requested currency's come back."""
    _sailing(db_session, fjl_tenant_id, operator="Fjord Line")
    _sailing(db_session, fjl_tenant_id, operator="Color Line", out_dep_time=time(8, 0))
    body = api.points(currency=requested)
    assert body["currency"] == expected
    assert len(body["points"]) == 2
    assert {p["curr"] for p in body["points"]} == {expected}
    assert {p["pos_market"] for p in body["points"]} == {POS[expected]}
    assert {p["tot_fare"] for p in body["points"]} == {FARES[expected][0]}


def test_currency_defaults_to_nok(api, db_session, fjl_tenant_id):
    _sailing(db_session, fjl_tenant_id)
    for body in (api.points(), api.points(currency="")):
        assert body["currency"] == "NOK"
        assert [p["curr"] for p in body["points"]] == ["NOK"]
        assert [p["tot_fare"] for p in body["points"]] == [1410]


@pytest.mark.parametrize("bad", ["USD", "GBP", "NOK,EUR", "N0K"])
def test_other_currencies_are_400(api, db_session, fjl_tenant_id, bad):
    _sailing(db_session, fjl_tenant_id)
    api.points(expect=400, currency=bad)
    api.history(expect=400, currency=bad)


# ── Priced rows only; no availability markers ───────────────────────────────

def test_closed_and_unpriced_rows_are_excluded(api, db_session, fjl_tenant_id):
    """Only fare-bearing rows become points; markers stay off even if asked."""
    _seed(db_session, fjl_tenant_id)                                  # priced 09:00
    # A whole-day closed marker: zero fare, 'C', stamped EUR by the ingestion
    # default and timed at the ingestion wall clock.
    _seed(db_session, fjl_tenant_id, total_fare=0, out_per_pax_fare=0, out_veh_fare=0,
          out_avail="C", curr_code="EUR", out_dep_time=time(5, 12), out_arr_time=None)
    # An open row with no price on a different sailing.
    _seed(db_session, fjl_tenant_id, total_fare=0, out_per_pax_fare=0, out_veh_fare=0,
          out_dep_time=time(14, 20), out_arr_time=time(18, 15))
    body = api.points(include_availability="true")
    assert [(p["dep_time"], p["tot_fare"]) for p in body["points"]] == [("09:00", 1410)]
    assert body["no_fare_days"] == []
    assert body["availability_suppressed"] is False
    # Nothing priced in EUR at all — the closed row's stray curr_code does
    # not smuggle it into the EUR view either.
    assert api.points(currency="EUR")["points"] == []


# ── The point contract ───────────────────────────────────────────────────────

def test_point_fields_follow_the_contract(api, db_session, fjl_tenant_id):
    """Every airline field filled per the spec, plus the nine ferry fields."""
    _seed(db_session, fjl_tenant_id, total_fare=1410, out_taxes=10, out_num_seats=42,
          out_cabin_desc="Window seat", out_cab_fare=55, out_num_pax=2, veh_size="6",
          cap_time=time(3, 41))
    _seed(db_session, fjl_tenant_id, operator="Color Line", out_taxes=None,
          out_dep_time=time(8, 0), out_arr_time=time(11, 15), prod_family="EC",
          out_cab_type="none", out_equip_name="SuperSpeed 1")
    body = api.points()
    assert body["cap_date"] == CAP_DATE.isoformat()
    assert body["routes"] == [ROUTE]
    assert body["truncated"] is False and body["truncated_routes"] == []

    color, fjord = body["points"]        # ordered by departure: 08:00 then 09:00
    assert set(fjord) == AIRLINE_POINT_KEYS | FERRY_POINT_KEYS
    assert fjord == {
        "market": ROUTE,
        "airline": "Fjord Line",
        "role": "reference",
        "flt_num": None,
        "origin": PORT_A,
        "destination": PORT_B,
        "dep_date": DEP_DATE.isoformat(),
        "dep_time": "09:00",
        "arr_time": "11:25",
        "duration_min": 145,
        "stops": None,
        "via": None,
        "trip_type": "OW",
        "cab_code": "Standardsete",
        "cab_name": "Window seat",
        "bkg_class": None,
        "ff_code": "ESTD",
        "equip_code": "Test Ship",
        "seats": 42,
        "curr": "NOK",
        "base_fare": 1400.0,
        "tax": 10.0,
        "yq": 0.0,
        "yr": 0.0,
        "tot_fare": 1410.0,
        "cap_date": CAP_DATE.isoformat(),
        "cap_time": "03:41:00",
        "dbd": 10,
        "ship": "Test Ship",
        "product": "ESTD",
        "pax_fare": 210.0,
        "veh_fare": 1200.0,
        "cab_fare": 55.0,
        "num_pax": 2,
        "veh_size": "6",
        "cabin_desc": "Window seat",
        "pos_market": "NO",
    }
    # Competitor side; NULL taxes read as 0 and leave base_fare = fare.
    assert (color["airline"], color["role"]) == ("Color Line", "competitor")
    assert (color["tax"], color["base_fare"], color["tot_fare"]) == (0.0, 1410.0, 1410.0)
    assert (color["equip_code"], color["ship"], color["ff_code"]) == ("SuperSpeed 1", "SuperSpeed 1", "EC")
    assert color["cab_name"] is None and color["seats"] is None
    assert color["duration_min"] == 195


def test_duration_over_24h_is_kept(api, db_session, fjl_tenant_id):
    """A cruise's span comes from the view, not airline's clock arithmetic.

    Departing 15:00 and arriving 10:00 two days later is 2,580 minutes;
    airline's _duration_minutes would read the clocks alone and call it 1,140.
    """
    _seed(db_session, fjl_tenant_id, org=PORT_A, dest=PORT_A, trip_type="Cruise",
          out_dep_time=time(15, 0), out_arr_date=DEP_DATE + 2 * DAY, out_arr_time=time(10, 0))
    (point,) = api.points(routes=f"{PORT_A}-{PORT_A}")["points"]
    assert point["duration_min"] == 2580
    assert point["trip_type"] == "CRUISE"
    assert airline._duration_minutes(point["dep_time"], point["arr_time"]) == 1140


# ── Route validation ─────────────────────────────────────────────────────────

def test_unknown_port_is_400(api, db_session, fjl_tenant_id):
    _sailing(db_session, fjl_tenant_id)
    body = api.points(expect=400, routes=f"Atlantis-{PORT_B}")
    assert "Atlantis" in body["detail"]
    api.points(expect=400, routes=f"{PORT_A}-Atlantis")
    api.points(expect=400, routes=None, origin="Atlantis", destination=PORT_B)
    api.history(expect=400, origin="Atlantis")
    # Real ports are not port codes: the airline-style shape is no shortcut.
    api.points(expect=400, routes="KRS-HIR")


@pytest.mark.parametrize("bad", [
    PORT_A,                                   # no separator
    f"{PORT_A}-{PORT_B}-{PORT_A}",            # two separators
    f"-{PORT_B}",
    f"{PORT_A}-",
    f"{'x' * 65}-{PORT_B}",                   # over the length bound
])
def test_malformed_route_is_400(api, db_session, fjl_tenant_id, bad):
    _sailing(db_session, fjl_tenant_id)
    api.points(expect=400, routes=bad)


def test_a_route_is_required(api, db_session, fjl_tenant_id):
    _sailing(db_session, fjl_tenant_id)
    api.points(expect=400, routes=None)
    api.points(expect=400, routes=" , ")
    api.points(expect=400, routes=None, origin=PORT_A)          # half a pair


def test_route_forms_and_canonical_spelling(api, db_session, fjl_tenant_id):
    """origin/destination works; any case is accepted, the stored spelling echoed."""
    _sailing(db_session, fjl_tenant_id)
    single = api.points(routes=None, origin=PORT_A, destination=PORT_B)
    assert single["routes"] == [ROUTE] and len(single["points"]) == 1
    loose = api.points(routes="testport a-TESTPORT B, Testport A-Testport B")
    assert loose["routes"] == [ROUTE]                            # deduped
    assert [p["market"] for p in loose["points"]] == [ROUTE]


def test_at_most_twenty_routes(api, db_session, fjl_tenant_id):
    for i in range(1, 6):                     # five fake ports -> 25 distinct pairs
        _seed(db_session, fjl_tenant_id, org=f"Testport {i}", dest=f"Testport {i}")
    pairs = [f"Testport {a}-Testport {b}" for a in range(1, 6) for b in range(1, 6)]
    ok = api.points(routes=",".join(pairs[:20]))
    assert len(ok["routes"]) == 20
    body = api.points(expect=400, routes=",".join(pairs[:21]))
    assert "20" in body["detail"]


# ── Who may call ─────────────────────────────────────────────────────────────

def test_identity_rules(api, db_session, fjl_tenant_id):
    """Mirrors /cfl/snapshots: FJL or platform admin; other tenants refused."""
    _sailing(db_session, fjl_tenant_id)
    for identity in ("WM", "DA", "5L", "JY", "PW", "ALT", "SHARED"):
        api.as_user(identity)
        api.points(expect=403)
        api.history(expect=403)
    api.as_user("RTS", roles=["TENANT_USER"])            # RTS but not an admin
    api.points(expect=403)
    api.as_user("RTS")
    assert len(api.points(tenant="FJL")["points"]) == 1
    assert len(api.points()["points"]) == 1
    api.points(expect=400, tenant="WM")
    api.as_user("FJL")
    api.points(expect=400, tenant="WM")
    api.history(expect=400, tenant="WM")


def test_real_app_puts_both_routes_behind_the_protected_chain(db_session, monkeypatch):
    """main.py's router-level gates, which the bare test app above leaves out.

    Through the REAL app, both routes must run the forced-password-change gate
    and the MFA-enrollment gate (`_protected`) before the handler: a caller who
    must change their password is refused, and with MFA enforced the caller is
    looked up (an unknown one is 401). No JWT, no real user, nothing written;
    moving the routes onto an unprotected router fails this test.
    """
    from app.core.config import settings
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.main import app as real_app

    caller = {"sub": str(uuid.uuid4()), "tenant_slug": "fjl", "roles": ["TENANT_ADMIN"],
              "token_type": "access", "must_change_password": True}
    monkeypatch.setattr(real_app, "dependency_overrides", {
        get_current_user: lambda: caller,
        get_db: lambda: db_session,
        get_tenant_db: lambda: db_session,
    })
    client = TestClient(real_app)
    requests = {
        POINTS: {"routes": ROUTE, "cap_date": CAP_DATE.isoformat()},
        HISTORY: {"origin": PORT_A, "destination": PORT_B, "airline": "Color Line",
                  "dep_date": DEP_DATE.isoformat()},
    }

    monkeypatch.setattr(settings, "mfa_enforced", False)
    for path, params in requests.items():
        resp = client.get(path, params=params)
        assert resp.status_code == 403, (path, resp.text)
        assert resp.json()["detail"]["code"] == "PASSWORD_CHANGE_REQUIRED"

    caller["must_change_password"] = False
    monkeypatch.setattr(settings, "mfa_enforced", True)
    for path, params in requests.items():
        resp = client.get(path, params=params)
        assert (resp.status_code, resp.json()["detail"]) == (401, "User not found"), path


# ── Filters ──────────────────────────────────────────────────────────────────

def test_filters_scope_the_points(api, db_session, fjl_tenant_id):
    """Operator, departure window, trip type, days left and capture date."""
    _seed(db_session, fjl_tenant_id)                                       # FL OW dbd 10
    _seed(db_session, fjl_tenant_id, operator="Color Line", out_dep_time=time(8, 0))
    _seed(db_session, fjl_tenant_id, out_dep_date=CAP_DATE + 3 * DAY,      # FL OW dbd 3
          out_arr_date=CAP_DATE + 3 * DAY)
    _seed(db_session, fjl_tenant_id, trip_type="Return", total_fare=2000,  # FL RT dbd 10
          out_dep_time=time(20, 0), out_arr_time=time(22, 25))
    _seed(db_session, fjl_tenant_id, cap_date=CAP_DATE + DAY,              # other capture
          out_dep_time=time(12, 0), out_arr_time=time(14, 25))

    def fares(**params):
        return sorted((p["airline"], p["dbd"], p["trip_type"]) for p in api.points(**params)["points"])

    assert fares() == [("Color Line", 10, "OW"), ("Fjord Line", 3, "OW"),
                       ("Fjord Line", 10, "OW"), ("Fjord Line", 10, "RT")]
    assert fares(airlines="Color Line") == [("Color Line", 10, "OW")]
    assert len(fares(airlines="Color Line, Fjord Line")) == 4
    assert fares(airlines="DFDS") == []
    assert fares(dep_from=(CAP_DATE + 5 * DAY).isoformat()) == [
        ("Color Line", 10, "OW"), ("Fjord Line", 10, "OW"), ("Fjord Line", 10, "RT")]
    assert fares(dep_to=(CAP_DATE + 5 * DAY).isoformat()) == [("Fjord Line", 3, "OW")]
    assert fares(trip_type="rt") == [("Fjord Line", 10, "RT")]
    assert fares(trip_type="CRUISE") == []
    assert fares(days_left="3") == [("Fjord Line", 3, "OW")]
    assert len(fares(days_left="3, 10,10")) == 4
    # The next capture is its own snapshot; it never leaks into this one.
    nxt = api.points(cap_date=(CAP_DATE + DAY).isoformat())
    assert [(p["dep_time"], p["dbd"]) for p in nxt["points"]] == [("12:00", 9)]


@pytest.mark.parametrize("params", [
    {"trip_type": "MULTI"},
    {"days_left": "ten"},
    {"days_left": "-1"},
    {"days_left": "1.5"},
    {"cap_date": "1999-02-30"},
    {"cap_date": "01-01-1999"},
    {"dep_from": "1999-13-01"},
    {"dep_to": "tomorrow"},
    # Non-ASCII digits (Arabic-Indic): sanitize_date's \d and strptime both
    # accept them, Postgres does not -- this was a 500.
    {"cap_date": "\u0661\u0669\u0669\u0669-01-01"},
    {"dep_from": "1999-01-1\u0662"},
    {"dep_to": "\u0661\u0669\u0669\u0669-01-31"},
    {"airlines": "Color Line;DROP"},
])
def test_bad_filter_values_are_400(api, db_session, fjl_tenant_id, params):
    _sailing(db_session, fjl_tenant_id)
    api.points(expect=400, **params)


def test_missing_cap_date_pins_the_newest_capture(api, db_session, fjl_tenant_id):
    """Never an unpinned scan: no cap_date means max(cap_date) of the view."""
    _sailing(db_session, fjl_tenant_id)
    invalidate("latest_date")
    newest = db_session.execute(text("SELECT max(cap_date) FROM vw_cfl_fjl_fares")).scalar()
    body = api.points(cap_date=None)
    assert body["cap_date"] == newest.isoformat()
    assert body["currency"] == "NOK"


# ── Capture window (a date range on the Latest Prices tab) ──────────────────

def _window(api, start: date, end: date, **params):
    return api.points(cap_date=None, cap_date_from=start.isoformat(), cap_date_to=end.isoformat(), **params)


def test_window_plots_the_newest_capture_with_fares_for_the_route(api, db_session, fjl_tenant_id):
    """FJL's Monday-only routes: the window's newest day overall has no fares
    for them, so the window lands on the newest day that does — one capture."""
    route2 = f"{PORT_B}-{PORT_A}"
    # Testport A -> B: captured on day 0 (a "Monday") and day 4.
    _sailing(db_session, fjl_tenant_id)
    _sailing(db_session, fjl_tenant_id, bump=100, cap_date=CAP_DATE + 4 * DAY,
             out_dep_time=time(12, 0), out_arr_time=time(14, 25))
    # Testport B -> A: day 0 only, so day 4 has nothing for it.
    _sailing(db_session, fjl_tenant_id, org=PORT_B, dest=PORT_A)

    body = _window(api, CAP_DATE, CAP_DATE + 6 * DAY)
    assert body["cap_date"] == (CAP_DATE + 4 * DAY).isoformat()
    assert [(p["dep_time"], p["tot_fare"]) for p in body["points"]] == [("12:00", 1510)]

    body = _window(api, CAP_DATE, CAP_DATE + 6 * DAY, routes=route2)
    assert body["cap_date"] == CAP_DATE.isoformat()
    assert [(p["market"], p["tot_fare"]) for p in body["points"]] == [(route2, 1410)]

    # A window ending before day 4 lands on day 0.
    body = _window(api, CAP_DATE, CAP_DATE + 3 * DAY)
    assert body["cap_date"] == CAP_DATE.isoformat()
    assert [p["dep_time"] for p in body["points"]] == ["09:00"]

    # From == To on a capture day is that day.
    one_day = _window(api, CAP_DATE + 4 * DAY, CAP_DATE + 4 * DAY)
    assert one_day["cap_date"] == (CAP_DATE + 4 * DAY).isoformat()
    assert one_day["route_cap_dates"] == {ROUTE: (CAP_DATE + 4 * DAY).isoformat()}

    # A single day names no per-route days.
    assert api.points()["route_cap_dates"] == {}


def test_window_resolves_each_route_on_its_own_day(api, db_session, fjl_tenant_id):
    """A daily route and a Monday-only route in one request: each keeps its
    own newest day instead of the Monday route vanishing under a shared one."""
    route2 = f"{PORT_B}-{PORT_A}"
    _sailing(db_session, fjl_tenant_id)                                     # A->B day 0
    _sailing(db_session, fjl_tenant_id, bump=100, cap_date=CAP_DATE + 4 * DAY,
             out_dep_time=time(12, 0), out_arr_time=time(14, 25))           # A->B day 4
    _sailing(db_session, fjl_tenant_id, org=PORT_B, dest=PORT_A)            # B->A day 0 only

    body = _window(api, CAP_DATE, CAP_DATE + 6 * DAY, routes=f"{ROUTE},{route2}")
    assert body["route_cap_dates"] == {ROUTE: (CAP_DATE + 4 * DAY).isoformat(),
                                       route2: CAP_DATE.isoformat()}
    assert body["cap_date"] == (CAP_DATE + 4 * DAY).isoformat()       # the newest of them
    assert sorted((p["market"], p["cap_date"], p["tot_fare"]) for p in body["points"]) == [
        (ROUTE, (CAP_DATE + 4 * DAY).isoformat(), 1510),
        (route2, CAP_DATE.isoformat(), 1410),
    ]
    # Ordered as the single-day query orders: by market.
    assert [p["market"] for p in body["points"]] == sorted(p["market"] for p in body["points"])


def test_window_honours_every_other_filter_when_picking_the_day(api, db_session, fjl_tenant_id):
    """The day picked must have something the other filters let through."""
    _seed(db_session, fjl_tenant_id, trip_type="Return", total_fare=2000)               # day 0: RT
    _seed(db_session, fjl_tenant_id, cap_date=CAP_DATE + 2 * DAY)                       # day 2: OW
    _seed(db_session, fjl_tenant_id, operator="Color Line", currency="DKK",            # day 3: DKK only
          cap_date=CAP_DATE + 3 * DAY)

    end = CAP_DATE + 5 * DAY
    assert _window(api, CAP_DATE, end)["cap_date"] == (CAP_DATE + 2 * DAY).isoformat()
    assert _window(api, CAP_DATE, end, trip_type="RT")["cap_date"] == CAP_DATE.isoformat()
    assert _window(api, CAP_DATE, end, trip_type="OW,RT")["cap_date"] == (CAP_DATE + 2 * DAY).isoformat()
    assert _window(api, CAP_DATE, end, currency="DKK")["cap_date"] == (CAP_DATE + 3 * DAY).isoformat()
    no_match = _window(api, CAP_DATE, end, airlines="Color Line")
    assert no_match["cap_date"] is None and no_match["points"] == []
    assert no_match["route_cap_dates"] == {}


def test_window_days_left_and_departure_bounds_move_the_day(api, db_session, fjl_tenant_id):
    """Days left (sent by the panel) and the departure bounds pick the day too."""
    _seed(db_session, fjl_tenant_id)                                        # day 0: dbd 10
    _seed(db_session, fjl_tenant_id, cap_date=CAP_DATE + 2 * DAY)           # day 2: dbd 8
    end = CAP_DATE + 5 * DAY
    assert _window(api, CAP_DATE, end)["cap_date"] == (CAP_DATE + 2 * DAY).isoformat()
    body = _window(api, CAP_DATE, end, days_left="10")
    assert body["cap_date"] == CAP_DATE.isoformat()
    assert [p["dbd"] for p in body["points"]] == [10]
    # dep_from after the only sailing: nothing in the whole window.
    later = _window(api, CAP_DATE, end, dep_from=(DEP_DATE + DAY).isoformat())
    assert later["cap_date"] is None and later["points"] == []


def test_trip_type_takes_several_values(api, db_session, fjl_tenant_id):
    _seed(db_session, fjl_tenant_id)                                                  # OW
    _seed(db_session, fjl_tenant_id, trip_type="Return", total_fare=2000,
          out_dep_time=time(20, 0), out_arr_time=time(22, 25))                         # RT

    def trips(value):
        return sorted(p["trip_type"] for p in api.points(trip_type=value)["points"])

    assert trips("OW") == ["OW"]
    assert trips("OW,RT") == ["OW", "RT"]
    assert trips(" rt , ow ,RT") == ["OW", "RT"]
    assert trips("CRUISE") == []
    api.points(expect=400, trip_type="OW,MULTI")


def test_window_with_no_fares_returns_no_capture(api, db_session, fjl_tenant_id):
    _sailing(db_session, fjl_tenant_id)
    body = _window(api, CAP_DATE + DAY, CAP_DATE + 9 * DAY)
    assert body["cap_date"] is None
    assert body["points"] == []
    assert body["routes"] == [ROUTE]


def test_explicit_cap_date_wins_over_a_window(api, db_session, fjl_tenant_id):
    _sailing(db_session, fjl_tenant_id)
    _sailing(db_session, fjl_tenant_id, bump=100, cap_date=CAP_DATE + 4 * DAY)
    body = api.points(cap_date=CAP_DATE.isoformat(),
                      cap_date_from=CAP_DATE.isoformat(),
                      cap_date_to=(CAP_DATE + 6 * DAY).isoformat())
    assert body["cap_date"] == CAP_DATE.isoformat()
    assert [p["tot_fare"] for p in body["points"]] == [1410]


@pytest.mark.parametrize("params", [
    {"cap_date_from": "1999-01-01"},                                   # half a window
    {"cap_date_to": "1999-01-05"},
    {"cap_date_from": "1999-01-05", "cap_date_to": "1999-01-01"},      # reversed
    {"cap_date_from": "1999-02-30", "cap_date_to": "1999-03-01"},      # not a date
    {"cap_date_from": "01-01-1999", "cap_date_to": "1999-03-01"},
])
def test_bad_windows_are_400(api, db_session, fjl_tenant_id, params):
    _sailing(db_session, fjl_tenant_id)
    api.points(expect=400, cap_date=None, **params)


# ── Per-market truncation ────────────────────────────────────────────────────

def test_truncation_is_per_market_with_a_sentinel(api, db_session, fjl_tenant_id, monkeypatch):
    """airline's rule: max(floor, MAX // n) per market, the +1 row flags a cut."""
    monkeypatch.setattr(cfl, "MAX_PRICE_POINTS", 4)
    monkeypatch.setattr(cfl, "_MIN_PER_ROUTE_POINTS", 1)       # 2 routes -> 2 each
    for hour in (7, 9, 11):
        _seed(db_session, fjl_tenant_id, out_dep_time=time(hour, 0), out_arr_time=time(hour + 2, 0))
    _seed(db_session, fjl_tenant_id, org=PORT_B, dest=PORT_A)
    body = api.points(routes=f"{ROUTE},{PORT_B}-{PORT_A}")
    assert body["truncated"] is True
    assert body["truncated_routes"] == [ROUTE]
    by_market = {}
    for p in body["points"]:
        by_market.setdefault(p["market"], []).append(p["dep_time"])
    # The earliest two departures survive on the cut market; the other is whole.
    assert by_market == {ROUTE: ["07:00", "09:00"], f"{PORT_B}-{PORT_A}": ["09:00"]}

    # Exactly at the cap is not a truncation.
    monkeypatch.setattr(cfl, "MAX_PRICE_POINTS", 6)            # 3 each
    body = api.points(routes=f"{ROUTE},{PORT_B}-{PORT_A}")
    assert body["truncated"] is False and body["truncated_routes"] == []
    assert len(body["points"]) == 4


def test_caps_and_window_mirror_airline():
    assert cfl.MAX_PRICE_POINTS == airline.MAX_PRICE_POINTS
    assert cfl.MAX_ROUTES_PER_REQUEST == airline.MAX_ROUTES_PER_REQUEST
    assert cfl._HISTORY_WINDOW_DAYS == airline._HISTORY_WINDOW_DAYS


# ── History ──────────────────────────────────────────────────────────────────

def _two_sailings_two_captures(db, tenant_id):
    """Color Line 08:00 and 20:00 on DEP_DATE, each captured twice, 3 currencies."""
    for cap_offset, bump in ((0, 0), (1, 40)):
        for hour, extra in ((8, 0), (20, 500)):
            _sailing(db, tenant_id, operator="Color Line", bump=bump + extra,
                     cap_date=CAP_DATE + cap_offset * DAY,
                     out_dep_time=time(hour, 0), out_arr_time=time(hour + 3, 15))


def test_history_is_keyed_by_dep_time_and_currency(api, db_session, fjl_tenant_id):
    _two_sailings_two_captures(db_session, fjl_tenant_id)
    body = api.history(dep_time="08:00")
    assert body["airline"] == "Color Line"
    assert (body["origin"], body["destination"]) == (PORT_A, PORT_B)
    assert body["dep_date"] == DEP_DATE.isoformat()
    assert body["flt_num"] is None and body["trip_type"] is None
    assert body["curr"] == "NOK"
    assert [(p["cap_date"], p["tot_fare"], p["dbd"]) for p in body["points"]] == [
        (CAP_DATE.isoformat(), 1410.0, 10),
        ((CAP_DATE + DAY).isoformat(), 1450.0, 9),
    ]
    # 'HHMM' is the same sailing; the evening one is its own series.
    assert api.history(dep_time="0800")["points"] == body["points"]
    evening = api.history(dep_time="20:00")
    assert [p["tot_fare"] for p in evening["points"]] == [1910.0, 1950.0]
    # Another point of sale is another series, never blended in.
    eur = api.history(dep_time="08:00", currency="eur")
    assert eur["curr"] == "EUR"
    assert [p["tot_fare"] for p in eur["points"]] == [172.0, 212.0]
    # Unpinned by dep_time: both sailings of the day, still one currency.
    both = api.history()
    assert sorted(p["tot_fare"] for p in both["points"]) == [1410.0, 1450.0, 1910.0, 1950.0]
    # Another operator's sailing is not this one.
    assert api.history(airline="Fjord Line")["points"] == []


def test_history_trip_type_and_window(api, db_session, fjl_tenant_id):
    """trip_type narrows the series; captures over 180 days out are dropped."""
    far_dep = CAP_DATE + 200 * DAY
    for cap_offset in (0, 30):                # 200 and 170 days before departure
        _seed(db_session, fjl_tenant_id, operator="Color Line", cap_date=CAP_DATE + cap_offset * DAY,
              out_dep_date=far_dep, out_arr_date=far_dep, out_dep_time=time(8, 0))
    _seed(db_session, fjl_tenant_id, operator="Color Line", trip_type="Return", total_fare=2600,
          cap_date=CAP_DATE + 30 * DAY, out_dep_date=far_dep, out_arr_date=far_dep,
          out_dep_time=time(8, 0))
    body = api.history(dep_date=far_dep.isoformat())
    assert sorted((p["dbd"], p["tot_fare"]) for p in body["points"]) == [(170, 1410.0), (170, 2600.0)]
    ow = api.history(dep_date=far_dep.isoformat(), trip_type="ow")
    assert ow["trip_type"] == "OW"
    assert [(p["dbd"], p["tot_fare"]) for p in ow["points"]] == [(170, 1410.0)]


@pytest.mark.parametrize("params, status", [
    ({"dep_time": "8am"}, 400),
    ({"dep_time": "24:00"}, 400),
    ({"trip_type": "MULTI"}, 400),
    ({"dep_date": "1999-02-30"}, 400),
    ({"dep_date": "\u0661\u0669\u0669\u0669-01-11"}, 400),   # non-ASCII digits: was a 500
    ({"destination": "Atlantis"}, 400),
    ({"airline": "Color Line;DROP"}, 400),
    ({"airline": None}, 422),                 # required by the route signature
])
def test_history_rejects_bad_input(api, db_session, fjl_tenant_id, params, status):
    _two_sailings_two_captures(db_session, fjl_tenant_id)
    api.history(expect=status, **params)


# ── Airline models stay untouched ────────────────────────────────────────────

def test_airline_models_are_not_widened():
    """The ferry fields live only on the subclasses; airline output is as before."""
    assert set(PricePointOut.model_fields) == AIRLINE_POINT_KEYS
    assert set(CflPricePointOut.model_fields) == AIRLINE_POINT_KEYS | FERRY_POINT_KEYS
    assert issubclass(CflPricePointOut, PricePointOut)
    assert issubclass(CflPricePointsResponse, PricePointsResponse)
    assert PricePointsResponse.model_fields["points"].annotation == list[PricePointOut]
    assert CflPricePointsResponse.model_fields["points"].annotation == list[CflPricePointOut]
    # route_cap_dates (window requests) is ferry-only; the airline response is untouched.
    assert "route_cap_dates" not in PricePointsResponse.model_fields
    assert set(CflPricePointsResponse.model_fields) == set(PricePointsResponse.model_fields) | {"route_cap_dates"}

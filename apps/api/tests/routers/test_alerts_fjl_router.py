"""Alert settings endpoints as FJL (ferry) — and the airline shape left alone.

Handlers are called directly (the convention of test_alert_rule_instances.py),
but on an RLS-ENFORCED session (the cpi_app role, tenant context set) so every
read is scoped exactly as in a request: FJL sees FJL's rules and events only.
The session runs inside an outer transaction that is rolled back at test end,
so the PATCHes below never persist.

Covers:
  * stops_disadvantage is never offered for FJL: absent from GET /rules, 404 on
    get / edit / preview / restore, 422 on create;
  * route options are FJL route-markets "<org>-<dest> (<CUR>)";
  * money units are never "USD" / "currency" for FJL; a price line's routes
    must share one currency (422 otherwise), which is then stored and shown;
  * ferry wording in descriptions and labels;
  * DA (airline) responses keep the catalogue's text, units and every family.

Run (throwaway copy inside cpi-api-1):
    pytest tests/routers/test_alerts_fjl_router.py -q
"""
import re

import pytest
from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.core.database import set_tenant_context
from app.routers.alerts import (
    create_rule, get_rule, list_routes, list_rules, preview_rule, restore_rule,
    update_rule,
)
from app.schemas.alerts import AlertRuleCreate, AlertRuleUpdate
from app.services.alerts.presets import PRESETS, tunables_payload

FJL_TENANT = "cc000000-0000-0000-0000-000000000001"
FJL_USER = "44444444-0000-0000-0000-000000000001"
ROUTE_MARKET = re.compile(r"^.+-.+ \((NOK|DKK|EUR)\)$")


@pytest.fixture
def rls_db():
    """db_session's rollback pattern, on the RLS engine (cpi_app)."""
    from app.core.database import engine_rls

    connection = engine_rls.connect()
    transaction = connection.begin()
    session = Session(bind=connection, autoflush=False, autocommit=False)
    nested = connection.begin_nested()

    @event.listens_for(session, "after_transaction_end")
    def restart_savepoint(_session, _trans):
        nonlocal nested
        if not nested.is_active:
            nested = connection.begin_nested()

    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def fjl(rls_db):
    set_tenant_context(rls_db, FJL_TENANT)
    if rls_db.execute(text("SELECT count(*) FROM alert_rule")).scalar() == 0:
        pytest.skip("FJL has no alert_rule rows in this DB")
    user = {"sub": FJL_USER, "email": "fjl@cruise.com", "roles": ["TENANT_ADMIN"]}
    return {"db": rls_db, "tid": FJL_TENANT, "user": user}


def _kw(ctx, identity="FJL"):
    return {"db": ctx["db"], "tenant_id": ctx["tid"], "user_identity": identity}


def test_fjl_rules_offer_four_families_and_never_usd(fjl):
    out = list_rules(**_kw(fjl))
    families = {r.preset_key for r in out}
    assert "stops_disadvantage" not in families
    assert {"undercut_position", "service_gap", "comp_price_move",
            "comp_price_threshold"} <= families
    for r in out:
        assert "flight" not in (r.description or "").lower()
        for t in r.tunables:
            assert t.unit not in ("currency", "USD"), (r.rule_key, t.key, t.unit)
            if t.key == "routes" and t.options:
                assert all(ROUTE_MARKET.match(o) for o in t.options), t.options
    by_key = {r.rule_key: r for r in out}
    sg = {t.key: t for t in by_key["service_gap"].tunables}
    assert sg["include_sold_out"].label == "Count days we sail but have no fare"
    assert sg["min_competitors"].unit == "operators"
    routes = next(t for t in by_key["undercut_position"].tunables if t.key == "routes")
    assert "Kristiansand-Hirtshals (NOK)" in (routes.options or [])
    mv = {t.key: t for t in by_key["comp_price_move"].tunables}
    assert mv["min_abs_move"].unit in ("DKK/EUR/NOK", "NOK", "DKK", "EUR")


def test_fjl_routes_endpoint_is_route_markets(fjl):
    routes = list_routes(db=fjl["db"], user_identity="FJL")
    assert routes and all(ROUTE_MARKET.match(r) for r in routes)
    assert not any(r.startswith("Bergen-Bergen") or "Testport" in r for r in routes)


def test_fjl_stops_is_never_offered(fjl):
    with pytest.raises(HTTPException) as e:
        get_rule("stops_disadvantage", **_kw(fjl))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        update_rule("stops_disadvantage", AlertRuleUpdate(is_active=True),
                    current_user=fjl["user"], **_kw(fjl))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        preview_rule("stops_disadvantage", AlertRuleUpdate(), **_kw(fjl))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        restore_rule("stops_disadvantage", current_user=fjl["user"], **_kw(fjl))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        create_rule(AlertRuleCreate(preset_key="stops_disadvantage", name="x"),
                    current_user=fjl["user"], **_kw(fjl))
    assert e.value.status_code == 422


def test_fjl_price_line_routes_must_share_a_currency(fjl):
    mixed = ["Kristiansand-Hirtshals (NOK)", "Kristiansand-Hirtshals (DKK)"]
    for call in (
        lambda: update_rule("comp_price_threshold",
                            AlertRuleUpdate(condition={"routes": mixed}),
                            current_user=fjl["user"], **_kw(fjl)),
        lambda: preview_rule("comp_price_threshold",
                             AlertRuleUpdate(condition={"routes": mixed}), **_kw(fjl)),
        lambda: create_rule(AlertRuleCreate(preset_key="comp_price_threshold",
                                            name="mixed", condition={"routes": mixed}),
                            current_user=fjl["user"], **_kw(fjl)),
    ):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 422
        assert "DKK, NOK" in e.value.detail["message"]
    with pytest.raises(HTTPException) as e:
        update_rule("comp_price_threshold",
                    AlertRuleUpdate(condition={"routes": ["AAA-BBB"]}),
                    current_user=fjl["user"], **_kw(fjl))
    assert e.value.status_code == 422


def test_fjl_price_line_refuses_a_currency_the_tenant_never_quotes(fjl):
    # Well-formed label, but FJL's fares are NOK / DKK / EUR only: a USD line
    # could match no fare and would put "USD" on the settings card.
    usd = ["Kristiansand-Hirtshals (USD)"]
    for call in (
        lambda: update_rule("comp_price_threshold",
                            AlertRuleUpdate(condition={"routes": usd, "value": 100}),
                            current_user=fjl["user"], **_kw(fjl)),
        lambda: preview_rule("comp_price_threshold",
                             AlertRuleUpdate(condition={"routes": usd}), **_kw(fjl)),
        lambda: create_rule(AlertRuleCreate(preset_key="comp_price_threshold",
                                            name="usd", condition={"routes": usd}),
                            current_user=fjl["user"], **_kw(fjl)),
    ):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 422
        assert "Kristiansand-Hirtshals (USD)" in e.value.detail["message"]


def test_fjl_price_line_stores_and_shows_its_currency(fjl):
    nok = ["Kristiansand-Hirtshals (NOK)", "Hirtshals-Kristiansand (NOK)"]
    out = update_rule("comp_price_threshold",
                      AlertRuleUpdate(condition={"routes": nok, "value": 1000,
                                                 "currency": "USD"}),
                      current_user=fjl["user"], **_kw(fjl))
    assert out.condition["currency"] == "NOK", "derived from the routes, never USD"
    value = next(t for t in out.tunables if t.key == "value")
    assert value.unit == "NOK"
    eur = ["Kristiansand-Hirtshals (EUR)"]
    out = update_rule("comp_price_threshold",
                      AlertRuleUpdate(condition={"routes": eur}),
                      current_user=fjl["user"], **_kw(fjl))
    assert out.condition["currency"] == "EUR"
    assert next(t for t in out.tunables if t.key == "value").unit == "EUR"


# ── the airline shape is untouched ───────────────────────────

@pytest.fixture
def da(rls_db, db_session):
    # Looked up on the superuser fixture: tenant/app_user reads need no RLS
    # context there, and that session is rolled back like this one.
    row = db_session.execute(text(
        "SELECT t.id AS tid, u.id AS uid, u.email FROM tenant t "
        "JOIN app_user u ON u.tenant_id = t.id WHERE t.slug = 'da' LIMIT 1")).first()
    if row is None:
        pytest.skip("DreamAir tenant/user not present in DB")
    set_tenant_context(rls_db, str(row.tid))
    return {"db": rls_db, "tid": str(row.tid),
            "user": {"sub": str(row.uid), "email": row.email, "roles": ["TENANT_ADMIN"]}}


def test_airline_rules_keep_catalogue_text_units_and_families(da):
    out = list_rules(**_kw(da, "DA"))
    presets = {r.rule_key: r for r in out if r.is_preset}
    assert set(presets) == set(PRESETS), "every family, stops included"
    stored = {r.rule_key: r.description for r in da["db"].execute(text(
        "SELECT rule_key, description FROM alert_rule WHERE is_preset")).all()}
    for key, r in presets.items():
        assert r.description == stored[key]
        expected = tunables_payload(PRESETS[key])
        assert [t.model_dump(exclude={"options"}) for t in r.tunables] == [
            {k: v for k, v in t.items() if k != "options"} for t in expected]
    value = next(t for t in presets["comp_price_threshold"].tunables if t.key == "value")
    assert value.unit == "currency"
    routes = next(t for t in presets["undercut_position"].tunables if t.key == "routes")
    assert routes.options and not any(ROUTE_MARKET.match(o) for o in routes.options)


def test_airline_price_line_accepts_any_routes_unchanged(da):
    stored = da["db"].execute(text(
        "SELECT condition_json ->> 'currency' FROM alert_rule "
        "WHERE rule_key = 'comp_price_threshold'")).scalar()
    out = update_rule("comp_price_threshold",
                      AlertRuleUpdate(condition={"routes": ["AAA-BBB", "CCC-DDD"]}),
                      current_user=da["user"], **_kw(da, "DA"))
    assert out.condition["routes"] == ["AAA-BBB", "CCC-DDD"]
    assert out.condition["currency"] == stored, "airline rules never re-derive it"
    assert next(t for t in out.tunables if t.key == "value").unit == "currency"

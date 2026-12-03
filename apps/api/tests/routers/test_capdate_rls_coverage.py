"""Every dataset a tenant dashboard's charts query must carry the cap_date RLS
clause, or that chart ignores the Cap date chip and sums every capture.

Found 2026-12-03: the 2026-09-01 parity work rebuilt PW's dashboard on new
datasets (slices 136-147) and added JY slices 148-150 and WM slice 110, but
none of those datasets was listed in TENANT_CAPDATE_ONLY_TABLES, so their
charts mixed all captures whatever date or range was picked. The names below
are the datasets those dashboards' charts use (superset.db, identical on dev
and prod).

Same conventions as test_fjl_guest_token_rls.py: the async handler is called
directly and the SupersetClient singleton is stubbed, so no live Superset is
needed and no real guest token is minted.

    pytest tests/routers/test_capdate_rls_coverage.py -q
"""
import asyncio

import pytest

from app.routers import superset as ss

# (app registry key, tenant) -> datasets its dashboard's charts query
DASHBOARD_DATASETS = {
    ("1", "JY"): [
        "jy_all_airlines_fares", "jy_velocity_normalized", "jy_pricing_recommendations",
        "jy_all_airlines_fares_availability", "jy_fare_composition", "jy_deployed_capacity",
    ],
    ("2", "PW"): [
        "pw_all_airlines_fares", "pw_pricing_recommendations",
        "pw_all_airlines_fares_availability", "pw_deployed_capacity", "pw_velocity_canonical",
    ],
    ("5", "WM"): [
        "wm_all_airlines_fares", "wm_all_airlines_fares_availability", "wm_pricing_recommendations",
        "wm_velocity_normalized", "wm_deployed_capacity",
    ],
}
CASES = [(key, tenant, names) for (key, tenant), names in DASHBOARD_DATASETS.items()]


@pytest.mark.parametrize("key, tenant, names", CASES)
def test_dashboard_datasets_are_listed(key, tenant, names):
    assert ss.DASHBOARDS[key]["tenant"] == tenant
    listed = ss.TENANT_TABLES.get(tenant, []) + ss.TENANT_CAPDATE_ONLY_TABLES.get(tenant, [])
    assert [n for n in names if n not in listed] == []


@pytest.mark.parametrize("key, tenant, names", CASES)
def test_guest_token_dates_every_dashboard_dataset(monkeypatch, key, tenant, names):
    ids = {name: 7000 + i for i, name in enumerate(names)}
    minted: list[list[dict]] = []

    async def fake_resolve(table_names):
        return [ids[n] for n in table_names if n in ids]

    async def fake_create_guest_token(dashboard_id, user_identity, rls_rules):
        minted.append([dict(r) for r in rls_rules])
        return "stub-token-not-a-jwt"

    monkeypatch.setattr(ss.superset_client, "resolve_dataset_ids", fake_resolve)
    monkeypatch.setattr(ss.superset_client, "create_guest_token", fake_create_guest_token)

    for dates, clause in (
        ({"cap_date_eq": "2026-09-28"}, "cap_date = '2026-09-28'"),
        ({"cap_date_from": "2026-09-22", "cap_date_to": "2026-09-28"},
         "cap_date >= '2026-09-22' AND cap_date <= '2026-09-28'"),
    ):
        params = {"cap_date_eq": None, "cap_date_from": None, "cap_date_to": None, "currency": None}
        params.update(dates)
        asyncio.run(ss.fetch_guest_token(key, user_identity=tenant, user_roles=["TENANT_ADMIN"], **params))
        dated = {r["dataset"] for r in minted[-1] if r["clause"] == clause}
        assert dated == set(ids.values()), f"{tenant}: undated {set(ids.values()) - dated}"

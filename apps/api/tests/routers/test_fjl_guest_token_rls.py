"""Guest-token RLS rules: FJL (registry "3" -> WinAir-style dashboard) vs the
airline tenants.

Same conventions as test_jy_filter_config.py: the async handler is invoked
directly with every parameter passed explicitly and the SupersetClient
singleton is monkeypatched, so no live Superset is needed and NO real guest
token is ever minted -- the fake create_guest_token only records the rules it
was handed.

Invariants (docs/fjl-winair-spec.md, sections 2 and 5):
  * FJL ALWAYS carries a currency clause on every currency-bearing dataset --
    the requested currency, else NOK -- on its own without a cap_date, ANDed
    with it otherwise. FJL fares are per-currency rows; a chart must never
    aggregate NOK, DKK and EUR together.
  * The dashboard-10 datasets are matched by NAME (their ids differ between
    environments) and get both the cap_date and the currency clause.
  * Every other tenant's rules are byte-identical to the pre-change algorithm,
    frozen below as _old_rules().

Run just this file (the full suite has known-unrelated failures):

    pytest tests/routers/test_fjl_guest_token_rls.py -q
"""
import asyncio

import pytest
from fastapi import HTTPException

from app.routers import superset as ss

# Superset dataset name -> id, as the stubbed /api/v1/dataset/ listing reports
# it. FJL's legacy datasets keep their real ids (the id-keyed currency map is
# keyed by them); the two dashboard-10 datasets get ids that are NOT dev's
# 59/60, proving they are matched by name.
FJL_NAME_IDS = {
    "vw_cfl_cpi_fjl_snapshot": 5,
    "vds_cfl_cheapest_competitor": 16,
    "FJL Pricing — Fare by Dep Date (Aggregated)": 19,
    "FJL Pricing — Fare by Cap Date (Aggregated)": 20,
    "FJL Pricing — Fare Monitor (Row-Level)": 21,
    "fjl_all_operators_fares": 9059,
    "fjl_pricing_recommendations": 9060,
}
_airline_names = []
for _tenant in sorted(set(ss.TENANT_TABLES) | set(ss.TENANT_CAPDATE_ONLY_TABLES)):
    if _tenant == "FJL":
        continue
    for _n in ss.TENANT_TABLES.get(_tenant, []) + ss.TENANT_CAPDATE_ONLY_TABLES.get(_tenant, []):
        if _n not in _airline_names:
            _airline_names.append(_n)
AIRLINE_NAME_IDS = {n: 1000 + i for i, n in enumerate(_airline_names)}
# One name the listing does not know, so "absent names are skipped" is exercised
# identically by the old and the new code.
AIRLINE_NAME_IDS.pop("pw_all_carriers_fares", None)
NAME_IDS = {**FJL_NAME_IDS, **AIRLINE_NAME_IDS}

# Loop order of the FJL rules: tenant view first, then the cap-date-only list.
FJL_CURRENCY_COLUMNS = [
    (5, "curr_code"), (16, "curr_code"), (19, "currency"), (20, "currency"),
    (21, "currency"), (9059, "currency"), (9060, "currency"),
]
FJL_TENANT_RULE = {"dataset": 5, "clause": "tenant_code = 'FJL'"}

# The id-keyed map exactly as it stood before this change (frozen reference).
OLD_FJL_CURRENCY_COLUMN_BY_DATASET = {
    5: "curr_code", 16: "curr_code",
    19: "currency", 20: "currency", 21: "currency",
    23: "currency", 24: "currency",
}

PARAM_SHAPES = [
    {},
    {"cap_date_eq": "2026-05-22"},
    {"cap_date_from": "2026-05-01", "cap_date_to": "2026-05-22"},
    {"cap_date_eq": "2026-05-22", "currency": "NOK"},
    {"cap_date_eq": "2026-05-22", "currency": "eur"},
    {"currency": "DKK"},
    {"cap_date_from": "2026-05-01", "cap_date_to": "2026-05-22", "currency": "dkk"},
]


@pytest.fixture
def superset_stub(monkeypatch):
    """Stub the SupersetClient singleton: canned dataset listing, recorded mints."""
    minted: list[dict] = []
    state = {"fail": False, "names": dict(NAME_IDS)}

    async def fake_resolve(table_names):
        if state["fail"]:
            raise RuntimeError("superset unreachable")
        return [state["names"][n] for n in table_names if n in state["names"]]

    async def fake_create_guest_token(dashboard_id, user_identity, rls_rules):
        minted.append({"dashboard_id": dashboard_id, "user": user_identity,
                       "rls": [dict(r) for r in rls_rules]})
        return "stub-token-not-a-jwt"

    monkeypatch.setattr(ss.superset_client, "resolve_dataset_ids", fake_resolve)
    monkeypatch.setattr(ss.superset_client, "create_guest_token", fake_create_guest_token)
    return minted, state


def _mint(app_id: str, identity: str, **kw) -> dict:
    params = {"cap_date_eq": None, "cap_date_from": None, "cap_date_to": None, "currency": None}
    params.update(kw)
    return asyncio.run(ss.fetch_guest_token(
        app_id, user_identity=identity, user_roles=["TENANT_ADMIN"], **params))


def _old_rules(tenant: str, identity: str, cap_date_eq=None, cap_date_from=None,
               cap_date_to=None, currency=None, names=None) -> list[dict]:
    """The guest-token rule builder exactly as it was before 2026-12."""
    names = NAME_IDS if names is None else names

    def resolve(ns):
        return [names[n] for n in ns if n in names]

    tenant_ids = resolve(ss.TENANT_TABLES.get(tenant, []))
    capdate_names = ss.TENANT_CAPDATE_ONLY_TABLES.get(tenant, [])
    capdate_ids = resolve(capdate_names) if capdate_names else []
    rules = [{"dataset": i, "clause": f"tenant_code = '{identity}'"} for i in tenant_ids]
    clause = None
    if cap_date_eq:
        clause = f"cap_date = '{cap_date_eq}'"
    elif cap_date_from and cap_date_to:
        clause = f"cap_date >= '{cap_date_from}' AND cap_date <= '{cap_date_to}'"
    if currency is not None:
        currency = currency.upper()
    if clause:
        for ds_id in tenant_ids + capdate_ids:
            c = clause
            if currency and ds_id in OLD_FJL_CURRENCY_COLUMN_BY_DATASET:
                c += f" AND {OLD_FJL_CURRENCY_COLUMN_BY_DATASET[ds_id]} = '{currency}'"
            rules.append({"dataset": ds_id, "clause": c})
    return rules


def _fjl_expected(date_clause, currency):
    rules = [dict(FJL_TENANT_RULE)]
    for ds_id, col in FJL_CURRENCY_COLUMNS:
        cur = f"{col} = '{currency}'"
        rules.append({"dataset": ds_id,
                      "clause": f"{date_clause} AND {cur}" if date_clause else cur})
    return rules


# ── Registry ─────────────────────────────────────


def test_registry_3_is_fjl_on_winair_dashboard():
    dash = ss.DASHBOARDS["3"]
    assert dash["tenant"] == "FJL"
    assert dash["superset_id"] == 9  # prod's WinAir-style FJL dashboard (dev = 10)
    assert dash["title"] == "Cruise/Ferry CPI Dashboard"
    assert dash["hidden_filter_columns"] == {
        "airline", "dtd_bucket", "price_status", "recommendation", "lowest_competitor",
    }
    for name in ("fjl_all_operators_fares", "fjl_pricing_recommendations"):
        assert name in ss.TENANT_CAPDATE_ONLY_TABLES["FJL"]
        assert ss.FJL_CURRENCY_COLUMN_BY_DATASET_NAME[name] == "currency"
    assert ss.FJL_DEFAULT_CURRENCY == "NOK"


# ── FJL: currency always, cap_date when given ────


def test_fjl_date_and_currency(superset_stub):
    minted, _ = superset_stub
    out = _mint("3", "FJL", cap_date_eq="2026-05-22", currency="dkk")
    assert out["token"] == "stub-token-not-a-jwt"
    assert minted[0]["dashboard_id"] == ss.DASHBOARDS["3"]["superset_id"]
    assert minted[0]["rls"] == _fjl_expected("cap_date = '2026-05-22'", "DKK")


def test_fjl_date_without_currency_defaults_to_nok(superset_stub):
    minted, _ = superset_stub
    _mint("3", "FJL", cap_date_eq="2026-05-22")
    assert minted[0]["rls"] == _fjl_expected("cap_date = '2026-05-22'", "NOK")


def test_fjl_currency_without_date_is_still_scoped(superset_stub):
    # The pre-2026-12 bug: no cap_date clause meant no currency clause either.
    minted, _ = superset_stub
    _mint("3", "FJL", currency="EUR")
    assert minted[0]["rls"] == _fjl_expected(None, "EUR")


def test_fjl_no_date_no_currency_is_nok(superset_stub):
    minted, _ = superset_stub
    _mint("3", "FJL")
    assert minted[0]["rls"] == _fjl_expected(None, "NOK")


def test_fjl_date_range_keeps_currency(superset_stub):
    minted, _ = superset_stub
    _mint("3", "FJL", cap_date_from="2026-05-01", cap_date_to="2026-05-22", currency="EUR")
    assert minted[0]["rls"] == _fjl_expected(
        "cap_date >= '2026-05-01' AND cap_date <= '2026-05-22'", "EUR")


@pytest.mark.parametrize("shape", PARAM_SHAPES)
def test_fjl_every_dataset_rule_names_exactly_one_currency(superset_stub, shape):
    minted, _ = superset_stub
    _mint("3", "FJL", **shape)
    want = (shape.get("currency") or "NOK").upper()
    rules = [r for r in minted[0]["rls"] if not r["clause"].startswith("tenant_code")]
    assert {r["dataset"] for r in rules} == {d for d, _c in FJL_CURRENCY_COLUMNS}
    for r in rules:
        named = [c for c in ss.ALLOWED_FJL_CURRENCIES if f"'{c}'" in r["clause"]]
        assert named == [want], r


def test_fjl_matches_old_rules_where_old_code_already_scoped(superset_stub):
    # Date + currency was the one shape the old code scoped: identical clauses
    # for every legacy dataset; only the two dashboard-10 datasets are new.
    minted, _ = superset_stub
    _mint("3", "FJL", cap_date_eq="2026-05-22", currency="EUR")
    old = _old_rules("FJL", "FJL", cap_date_eq="2026-05-22", currency="EUR",
                     names={k: v for k, v in NAME_IDS.items()
                            if k not in ss.FJL_CURRENCY_COLUMN_BY_DATASET_NAME})
    new_legacy = [r for r in minted[0]["rls"] if r["dataset"] not in (9059, 9060)]
    assert new_legacy == old


def test_fjl_new_datasets_absent_contribute_nothing(superset_stub):
    # e.g. an environment where dashboard 10 is not provisioned yet
    minted, state = superset_stub
    for name in ss.FJL_CURRENCY_COLUMN_BY_DATASET_NAME:
        state["names"].pop(name)
    _mint("3", "FJL", cap_date_eq="2026-05-22")
    assert minted[0]["rls"] == [r for r in _fjl_expected("cap_date = '2026-05-22'", "NOK")
                                if r["dataset"] not in (9059, 9060)]


def test_fjl_fails_closed_when_datasets_cannot_be_resolved(superset_stub):
    minted, state = superset_stub
    state["fail"] = True
    with pytest.raises(HTTPException) as e:
        _mint("3", "FJL", cap_date_eq="2026-05-22", currency="NOK")
    assert e.value.status_code == 502
    assert minted == []          # no unscoped token was minted


def test_fjl_rls_rules_refuses_an_unvalidated_currency():
    with pytest.raises(ValueError):
        ss._fjl_rls_rules([5], None, "NOK' OR '1'='1", {5: "curr_code"})


# ── Every other tenant: byte-identical ───────────


AIRLINE_APP_IDS = [k for k, v in ss.DASHBOARDS.items() if v["tenant"] != "FJL"]


@pytest.mark.parametrize("app_id", AIRLINE_APP_IDS)
@pytest.mark.parametrize("shape", PARAM_SHAPES)
def test_non_fjl_rules_byte_identical(superset_stub, app_id, shape):
    minted, _ = superset_stub
    tenant = ss.DASHBOARDS[app_id]["tenant"]
    _mint(app_id, tenant, **shape)
    assert minted[0]["dashboard_id"] == ss.DASHBOARDS[app_id]["superset_id"]
    assert minted[0]["rls"] == _old_rules(tenant, tenant, **shape)
    assert not any("currency" in r["clause"] or "curr_code" in r["clause"]
                   for r in minted[0]["rls"])


def test_non_fjl_resolution_failure_unchanged(superset_stub):
    # Old behaviour, kept for airlines: log and mint with no dataset rules.
    minted, state = superset_stub
    state["fail"] = True
    _mint("5", "WM", cap_date_eq="2026-05-22")
    assert minted[0]["rls"] == []


def test_airline_set_covers_every_airline_tenant():
    assert {ss.DASHBOARDS[k]["tenant"] for k in AIRLINE_APP_IDS} == {
        "JY", "PW", "ALT", "WM", "DA", "5L"}


# ── Validation + access, unchanged ───────────────


@pytest.mark.parametrize("app_id,identity", [("3", "FJL"), ("5", "WM")])
def test_invalid_currency_rejected(superset_stub, app_id, identity):
    minted, _ = superset_stub
    with pytest.raises(HTTPException) as e:
        _mint(app_id, identity, cap_date_eq="2026-05-22", currency="USD")
    assert e.value.status_code == 400
    assert minted == []


def test_dashboard_3_is_fjl_only(superset_stub):
    minted, _ = superset_stub
    for identity in ("WM", "RTS"):
        with pytest.raises(HTTPException) as e:
            _mint("3", identity)
        assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        _mint("5", "FJL")
    assert e.value.status_code == 403
    assert minted == []

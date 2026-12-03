# FJL joins the WinAir family — build spec (dev)

Owner request 2026-12-02: "The UI of FJL should be the same as WinAir, with the
same features." FJL = Fjord Line, the cruise/ferry tenant (slug `fjl`, tenant
code `FJL`, module `cfl_fjl`, tenant uuid `cc000000-0000-0000-0000-000000000001`,
user `fjl@cruise.com` = app_user `44444444-0000-0000-0000-000000000001`, app
dashboard registry key `"3"`). WinAir (WM, registry key `"5"`, Superset dash 6)
is the canonical reference. DEV ONLY — production is a later, separately
approved step.

## 1. Owner decisions (binding)

| # | Decision |
|---|---|
| D1 | NEW Superset dashboard in WinAir's layout. Dashboard 2 and its datasets/slices are NOT modified (instant fallback = point registry "3" back at dash 2). |
| D2 | Brand = Fjord Line logo red `#D7002B` + WinAir's light teal-grey filter card, verbatim. In charts, competitor Color Line moves off red to blue. |
| D3 | Airline-only parts are DROPPED (not adapted): no Velocity tab, no Deployed Capacity, no Flight Number filter, no Stops filter, no sold-out / not-on-sale markers, no stops alert. |
| D4 | FJL-only charts kept in an extra last tab "More" (clones of slices 62, 65, 66, 69, 70). KPI tiles hidden for FJL (one-line revert). |
| D5 | Alerts built in the same go and switched on together with the dashboard (dev). |
| D6 | Currency: a NOK / DKK / EUR chip beside the date chip, default NOK, drives every tab (guest token RLS) AND Latest Prices. |
| D7 | Data-table page (CflCpiPage): brand colours only. |

## 2. Hard invariants (every agent)

1. **Never mix currencies.** FJL fares are per-currency ROWS (one row per point
   of sale: Norwegian site NOK, Danish site DKK, German site EUR), never
   FX-converted. Every aggregate, chart, API response, alert grain and price
   line stays inside ONE currency.
2. **Airline tenants byte-identical.** WM, DA, 5L, JY, PW, ALT behaviour,
   API responses, SQL, alert scope/dedupe keys and UI must not change. Any
   shared-code change is gated so non-FJL paths are untouched. Prove it.
3. **Additive only.** Never modify/delete existing Superset dashboards,
   slices, datasets, Postgres views/tables. Clone alongside. superset.db:
   timestamped IST backup + in-DB backup table before any write; single
   transaction; `--show/--dry-run/--apply/--revert`.
4. **No secrets in output.** Never print passwords, tokens, JWTs, guest tokens
   or env var VALUES. Pass tokens via files, never on a command line.
5. **No production access.** Dev host only (`ssh docker-host`).
6. **Shared dev stack.** `~/CPI` is the LIVE dev checkout (Vite HMR + uvicorn
   reload) and another session has an uncommitted `apps/web/src/pages/login/LoginPage.tsx`
   there — never edit, commit, stash or checkout in `~/CPI`. Build only in your
   own worktree. Never restart/recreate containers. Never run `alembic`.

## 3. Data — `vw_cfl_fjl_fares` (migration 050, LIVE on dev DB)

Flat, one row per scraped fare (source × route × sailing), FJL only, blank-dest
rows excluded, closed rows KEPT. Partial indexes `ix_cfl_snap_fjl_grid
(cap_date, cap_time, id)` and `ix_cfl_snap_fjl_history (org, dest,
out_dep_date, cap_date)` WHERE tenant_code='FJL' (both valid; plans verified).

| column | meaning |
|---|---|
| id, tenant_code, cap_date, cap_time, org, dest, source | raw |
| route | `org || ' → ' || dest` — e.g. `Kristiansand → Hirtshals` (same label format as WM's `route` and dash 2's) |
| operator | `Fjord Line` / `Color Line` / `Go Nordic` / `DFDS` (else domain) |
| role | `reference` (Fjord Line) / `competitor` |
| market | point of sale `NO` / `DK` / `DE` |
| currency | `NOK` / `DKK` / `EUR` from the point of sale (= curr_code on 100% of priced rows; repairs closed rows) — never NULL on dev |
| travel_date | out_dep_date |
| dep_time, arr_time | `'HH24:MI'` text; NULL on closed rows |
| duration_min | int minutes, midnight-rollover fixed; crossings 145–325, overnight 660–1080, cruises up to 2820 (> 24h!) |
| days_left | travel_date − cap_date (0–249 daily, up to 364 on Monday files) |
| dtd_bucket | `00-07` `08-14` `15-30` `31-60` `60+` (WM's buckets) |
| ship | vessel name (SuperSpeed 1/2, Fjord FSTR., MS Bergensfjord, MS Stavangerfjord) |
| trip_type | `OW` / `RT` / `CRUISE` (normalised) |
| product | prod_family (EC, ESTD, WCD100, 'Standard' default) |
| cabin_type, cabin_desc, num_pax, veh_size, seats | raw passthrough (trimmed) |
| fare | `NULLIF(total_fare, 0)` — NULL = no fare |
| pax_fare, veh_fare, cab_fare, taxes | fare split (taxes always 0 in this feed) |
| availability_status | `on_sale` / `closed` (whole-day 'C' marker) / `no_fare` |
| avail_code | raw out_avail |

Facts: 2026-05-22 = 8,935 rows (8,588 priced). Daily files: 4 routes
(Kristiansand↔Hirtshals both operators; Larvik↔Hirtshals Color only); Monday
"wide" files add 11 routes incl. cruises (org = dest). Only Kristiansand↔Hirtshals
is head-to-head. (operator, market, route, travel_date, dep_time) is unique
among priced rows of a capture. Dev data ends 2026-05-22.

## 4. Ferry Latest Prices API (agent `api`)

Router `apps/api/app/routers/cfl.py` (prefix `/api/v1/cfl`). FJL users only
(platform admin may pass `tenant=FJL`; anything else 403/400 — mirror the
existing cfl.py checks). Reads ONLY `vw_cfl_fjl_fares`; always pins
`cap_date =` (default newest via `max(cap_date)`). Bind every value; never
interpolate. No edits to `routers/airline.py` or `schemas/airline.py`.

`GET /api/v1/cfl/price-points` → `CflPricePointsResponse`
- `routes` CSV of `ORG-DST` using port NAMES (`Kristiansand-Hirtshals`), max 20
  (`MAX_ROUTES_PER_REQUEST` semantics), or `origin`+`destination`. Split on the
  single `-`; validate each name exists among the FJL ports (DISTINCT org/dest,
  cached) → 400 otherwise.
- `currency` NOK|DKK|EUR, default NOK, case-insensitive, else 400.
- `cap_date`, `airlines` (CSV operator names), `dep_from`, `dep_to`,
  `trip_type` (OW/RT/CRUISE), `days_left` (CSV ints, optional),
  `include_availability` (accepted, ignored: `no_fare_days` always `[]`, per D3).
- Points: priced rows only (`fare IS NOT NULL`), one per row, per-market cap
  identical to airline (`max(1000, MAX_PRICE_POINTS // n)` + sentinel →
  `truncated`, `truncated_routes`).
- Point fields (subclass `CflPricePointOut(PricePointOut)`, new file
  `schemas/cfl_prices.py` or appended to `schemas/cfl.py`): `market`=`ORG-DST`,
  `airline`=operator, `role`, `flt_num`=None, `origin`=org,
  `destination`=dest, `dep_date`, `dep_time`, `arr_time`, `duration_min` (from
  the view, NOT recomputed — cruises exceed 24h), `stops`=None, `via`=None,
  `trip_type`, `cab_code`=cabin_type, `cab_name`=cabin_desc, `bkg_class`=None,
  `ff_code`=product, `equip_code`=ship, `seats`, `curr`=currency,
  `base_fare`=fare−taxes, `tax`=taxes(0 if NULL), `yq`=0, `yr`=0,
  `tot_fare`=fare, `cap_date`, `cap_time`, `dbd`; PLUS optional ferry fields
  `ship`, `product`, `pax_fare`, `veh_fare`, `cab_fare`, `num_pax`, `veh_size`,
  `cabin_desc`, `pos_market` (NO/DK/DE).
- Response `currency` = the requested currency.

`GET /api/v1/cfl/price-points/history` → `PriceHistoryResponse` (reuse the
airline schema class read-only)
- required `origin`, `destination`, `airline` (operator), `dep_date`; optional
  `dep_time` (HH:MM), `trip_type`; `currency` default NOK.
- Identity of a sailing = route + operator + dep_date (+ dep_time) + currency
  (+ trip_type). Same 180-day capture window as airline. `flt_num` None.

Tests: `apps/api/tests/routers/test_cfl_price_points.py` — fixture rows in
`cfl_cpi_snapshot` with tenant_code 'FJL', cap_date 1999-01-0x and FAKE port
names (e.g. `Testport A`/`Testport B`), inserted and removed by the test; cover
currency isolation (3 POS rows per sailing → only requested currency
returned), closed rows excluded, route validation 400, non-FJL identity 403,
history keyed by dep_time, duration > 1440 preserved. Follow the existing
TestClient dependency-override pattern in `apps/api/tests`.

## 5. Superset dashboard 10 (agent `superset`)

Model on `scripts/superset_provision_dreamair.py` / `scripts/superset/parity_pw_rebuild.py`.
New script `scripts/superset/fjl_dash10_provision.py`. Dev max ids at start:
slice 152, table 58, dashboard 9 (9 is an empty unpublished draft — do not
touch) → expect datasets 59+, slices 153+, dashboard 10 (read live max first).

Datasets (virtual, database = the one ds 32 uses):
- `fjl_all_operators_fares` ≈ ds32:
  `SELECT travel_date, operator AS airline, fare, route, org AS origin, dest AS destination, trip_type, cap_date, role, dtd_bucket, days_left, ship, dep_time, duration_min, currency, market, product, pax_fare, veh_fare, cab_fare, taxes FROM vw_cfl_fjl_fares WHERE fare IS NOT NULL`
  (verbose name of `airline` = "Operator").
- `fjl_pricing_recommendations` ≈ ds33 — ONE grouped pass so the guest-token
  RLS (`cap_date = …`, `currency = …`, applied on the outer query) pushes into
  the GROUP BY keys: per (route, origin, destination, travel_date, cap_date,
  trip_type, currency): `fjl_price = MIN(fare) FILTER (role='reference')`,
  `lowest_comp_price = MIN(fare) FILTER (role='competitor')`,
  `lowest_competitor = (array_agg(operator ORDER BY fare, operator) FILTER (role='competitor'))[1]`;
  keep rows where both exist; then WM's exact `price_gap_pct`, `price_status`
  (±5), `recommendation` (>15 Reduce, >5 Monitor, ≥−5 No Change, else Consider
  Increase), `recommended_change` (= lowest_comp_price − fjl_price; NO `_usd`),
  `dtd_bucket`, `days_left`, `ref_dep_date` (= travel_date). EXPLAIN the
  RLS-wrapped query to prove pushdown.

Slices (clone WM's params; fare format `,.0f` — NEVER `$`; titles are canon):
| tab (node id, label) | sub-tab | slice (viz) | from WM |
|---|---|---|---|
| TAB-fjlNav1 "Avg_Fare" | 📈 Line | Lowest Available Fare by Travel_Date (echarts_timeseries_line, MIN fare by airline over travel_date) | 109 minus availability query B |
| | 📊 Bar | Lowest Available Avg_Fare by Travel_Date (echarts_timeseries_bar) | 105 |
| | 📋 Table | Lowest Available Avg_Fare by Travel_Date (table) | 106 |
| TAB-fjlNav2 "Min/Max_Fare" | 📈 Line | Min/Max_Fare by Travel_Date | 95 |
| | 📋 Table | Min/Max_Fare by Travel_Date | 100 |
| TAB-fjlNav3 "Competitor Breakdown" | 📊 Bar | Competitor Breakdown | 111 |
| | 📋 Table | Competitor Breakdown | 102 |
| | 🧾 Composition | Fare Composition — Passenger / Vehicle / Cabin (dist_bar; AVG pax/veh/cab fare) | 107 |
| TAB-fjlNav4 "Pricing Recommendations" | 📋 Detail | Pricing Recommendations (table; fjl_price, lowest_comp_price, lowest_competitor, price_status, recommendation, recommended_change, currency) | 96 |
| | 📊 Summary | Pricing Recommendations — Summary (header override "Pricing Recommendations") | 112 |
| TAB-fjlNav5 "More" | 🗺 Heatmap · 🚗 Vehicle vs Pax · 🟢 Availability · 📈 Trend by Capture Date · 📋 Fare Monitor | clones of FJL slices 62, 66, 65, 69, 70 on their ORIGINAL datasets (5, 5, 5, 20, 21) | — |

Layout: ROOT → GRID → `TABS-fjlTopNav` as the ONLY grid child (so
`/tabs` reports `tabs_are_navigation: true`); each nav TAB nests a sub-TABS
whose TABs hold one ROW with one CHART (width 12), exactly WM's shape.

Native filters (all `filter_select`, multi, no default) — order = bar order:
| id | name | target | scope |
|---|---|---|---|
| NATIVE_FILTER-fjl-Airline | Operator | fares.airline | fare charts |
| NATIVE_FILTER-fjl-Route | Route (O&D) | fares.route | all canonical charts + the ds5-based More charts (ds5 has a `route` calc column) |
| NATIVE_FILTER-fjl-DtD | Days to Departure | fares.dtd_bucket | canonical charts |
| NATIVE_FILTER-fjl-PricePos | Price Position | recos.price_status | reco charts |
| NATIVE_FILTER-fjl-PriceAction | Pricing Action | recos.recommendation | reco charts |
| NATIVE_FILTER-fjl-CheapComp | Cheapest Competitor | recos.lowest_competitor | reco charts |
| NATIVE_FILTER-fjl-DaysLeft | Days Left | fares.days_left | canonical charts |
| NATIVE_FILTER-fjl-TripType | Trip Type | fares.trip_type | canonical charts |
Write BOTH `scope.excluded` and a correct `chartsInScope` (the API trusts
chartsInScope). Visible in the app bar: Route (O&D), Days Left, Trip Type.

CSS: start from dash 6's css; `#TABS-wmTopNav` → `#TABS-fjlTopNav`; marked
blocks renamed `FJL-EMBED-HIDE-FILTERBAR v1`, `FJL-EMBED-HIDE-TOPTABS v1`,
`FJL-TAB-INK-RED v1` (ink `#D7002B`). Both embed blocks stay gated to the
embedded view.

label_colors (dashboard json_metadata; plus slice params for Explore):
operators `Fjord Line #D7002B`, `Color Line #2A78D6`, `Go Nordic #1BAF7A`,
`DFDS #C08A00`; every composite series key Superset actually builds (verify by
fetching chart data — `"Min Fare, Fjord Line"`-style, `" (1)"` twins, both word
orders); website keys used by the More charts (`fjordline.com/*` red,
`colorline.*` blue, `gonordiccruiseline.*` mint); composition metric labels
(three distinct non-operator hues from WinAir's palette); recommendations
`Reduce #D7002B`, `Monitor #C08A00`, `No Change #64748B`, `Consider Increase #1BAF7A`;
availability pie `Available #1BAF7A`, `Sold Out #F39C12`. Verify with
`scripts/superset/verify_dashboard_colors.py 10 <unscoped-guest-token-file>`
(token minted in-container, never printed).

Embedded: `embedded_dashboards` row (allowed_domains as dash 6's); dashboard
published; owners as dash 6.

`apps/api/app/routers/superset.py` (same agent):
- `DASHBOARDS["3"]` → superset_id 10 + new uuid + embedded_uuid +
  `hidden_filter_columns = {"airline","dtd_bucket","price_status","recommendation","lowest_competitor"}`;
  keep a comment with dash 2's ids for rollback; title stays FJL's.
- `TENANT_CAPDATE_ONLY_TABLES["FJL"]` += `fjl_all_operators_fares`, `fjl_pricing_recommendations` (keep existing entries).
- Currency RLS: add a NAME-keyed map for the new datasets (column `currency`,
  resolved through the cached name→id map) alongside the existing id-keyed
  map; and FIX the bug where the currency clause is only emitted when a
  cap_date clause exists (ss ~725-730): for the FJL tenant a currency clause is
  ALWAYS emitted (requested, else `NOK`), alone or ANDed with cap_date. Non-FJL
  tenants' rules byte-identical.
- Update the stale "eleven"/kept-filters comments only if touched.
- Tests: update `tests/routers/test_jy_filter_config.py` / `test_pw_filter_config.py`
  assertions that registry "3" hides nothing; add a guest-token RLS rule test
  (with/without date, FJL vs WM) that never mints a real token (mock the client).

## 6. Frontend (agent `web`)

- `components/dashboard/fjlTheme.ts`: copy of `bannerTheme.ts`;
  `BANNER_BG '#D7002B'`, `BANNER_HEADER_BG '#AC0022'` (white-on 5.35:1 /
  7.56:1), brandInk lighten 0.3 in dark mode, SCOPE_* aliases, FILTER_* =
  WinAir's values verbatim, `FILTER_SKELETON_COUNT = 3`. `docs/fjl-palette.md`
  with measured contrast.
- `tenantChrome.ts`: `FJL_CHROME`; `CHROME_BY_TENANT.fjl`.
- `tenantCarrierColors.ts`: FJL table keyed `fjl` with the four operators.
- `pages/superset/dashboardAccess.ts`: `'3'` in `NO_CHART_VIEW_DASHBOARDS`.
- `DashboardViewerPage.tsx`: FJL currency chip (NOK/DKK/EUR, default NOK)
  in the WinAir header next to the date chip; change → re-embed (deferred via
  the existing stale-embed flag while Latest Prices is showing) and refetch
  Latest Prices. KPI row gate → ALT only. Latest Prices scope for FJL: route
  (label `A → B` → market `A-B`), days_left, trip_type; default route
  `Kristiansand → Hirtshals` when offered (else first option); duration help
  text must not claim a 24h cap for FJL. WM/DA/5L/JY/PW unchanged.
- `winair/LatestPricesPanel.tsx`, `winair/PriceDetailCard.tsx`,
  `winair/priceChartTheme.ts`: FJL (cfl tenant) calls the cfl endpoints with
  the currency; ferry wording (Ship / Departure / Crossing time / Product /
  Cabin / Passenger · Vehicle · Cabin fare split; boat icon); no stops/flight
  fields; duration slider handles > 24h for FJL; history via the cfl history
  endpoint with currency + dep_time.
- `api/client.ts`, `api/httpClient.ts`, `api/mockClient.ts`: cfl price-point
  types (`CflPricePoint extends PricePoint`) + `listCflPricePoints`,
  `getCflPriceHistory`.
- `mock/navigation.ts`: FJL module entry gains a "Pricing" child
  (`/cpi/cruise/fjl`); no Velocity child.
- `pages/cfl/CflCpiPage.tsx`: brand accents from `useTenantChrome()` (tab
  indicator, Export, spinner, empty state) mirroring AirlineCpiPage.
- Labels: FJL label `Cruise/Ferry CPI – FJL` wherever TENANT_LABELS live.

## 7. Alerts (agent `alerts`)

Design: FJL alerts evaluate per ROUTE-MARKET — the route key is
`"<org>-<dest> (<CUR>)"`, e.g. `Kristiansand-Hirtshals (NOK)`. Every scope /
dedupe key, payload, message and rank is therefore single-currency with ZERO
change to the evaluator's grain logic for airlines.
- `services/alerts/views.py`: `ALERT_VIEW_MAP = {**AIRLINE_VIEW_MAP, "FJL": "vw_cfl_fjl_fares"}`
  (do NOT add FJL to AIRLINE_VIEW_MAP) + a per-tenant source kind (`airline`
  default, `cfl` for FJL).
- `services/alerts/queries.py`: cap_date-only helpers work unchanged on the
  view; `load_capture` / `load_service_capture` dispatch to NEW cfl loaders for
  kind `cfl` (same dataclasses; own = role 'reference'; competitor_count from
  the competitor set; currency from the view; exclude cruises org = dest;
  service days: scheduled = any own row incl. closed, on_sale = own priced,
  stops NULL). Airline SQL strings byte-identical.
- `presets.py` / `routers/alerts.py`: stops_disadvantage not offered for cfl
  (hidden from lists, never activatable); route / competitor / window options
  for FJL come from the view in the route-market format; threshold rule for
  FJL requires its routes to share ONE currency (422 otherwise) and stores it;
  never show "USD" for FJL (unit = the route's currency).
- Evaluator wording: "sailing" instead of "flight" for FJL only (airline
  message strings byte-identical).
- `ingestion/service.py` hook: also fire for FJL's CFL jobs (airline path
  unchanged), if it is a contained change.
- `docker-compose.yml`: `CPI_ALERTS_TENANT_CODES` default += `FJL` (edit only;
  NOT applied — no recreate).
- Web: `alerts/alertsAccess.ts` `ALERTS_MODULES` += `'cfl_fjl'`;
  `pages/alerts/TunableField.tsx` currency unit; `alerts/formatAlert.ts` /
  `AlertsPage.tsx` ferry wording, no stops for FJL.
- `scripts/alerts/fjl_tuning_sim.py`: DRY-RUN harness over FJL's captures →
  recommended FJL preset values (4 presets) with measured event volumes.
- Proof of invariant 2: dry-run evaluate every airline tenant on the old and
  new code → identical summaries; FJL dry-run evaluate produces only
  single-currency route-markets. NO live evaluate, NO gate flips (integration
  does those).

## 8. Integration (lead, after review)

Merge agent branches → `feat/fjl-winair` → live dev branch; `alembic upgrade
head` (050 already applied by hand; stamps); `docker compose up -d api worker
beat` (env); tenant_feature alerts=true for FJL + preset retune (backups);
live evaluate FJL; airline evaluate → created 0; verify tabs / filter-config /
filter-params / permalink / guest-token RLS / price-points as FJL; owner does
the visual check after enrolling MFA.

## 9. Testing recipes (dev host)

- API tests WITHOUT touching the live tree: `docker cp ~/CPI-fjl-<x>/apps/api
  cpi-api-1:/tmp/fjlwt_<x>` then `docker exec -w /tmp/fjlwt_<x> -e
  PYTHONPATH=/tmp/fjlwt_<x> cpi-api-1 python -m pytest <tests> -q`, then
  `docker exec cpi-api-1 rm -rf /tmp/fjlwt_<x>`. Re-copy after every edit.
- Frontend type-check: `docker run --rm -v ~/CPI-fjl-web/apps/web:/app -v
  225cea938772826f6ceb9620b80959a7433115806481b7d09c16cb28fdf6d590:/app/node_modules:ro
  -w /app cpi-web npx tsc --noEmit` — baseline is 13 pre-existing errors
  (mock/types); add zero.
- In-container TestClient as FJL: override `get_current_user`,
  `get_user_identity` → "FJL", `get_user_roles` → ["TENANT_ADMIN"],
  `enforce_password_change`, `require_mfa_satisfied`; real sub
  `44444444-0000-0000-0000-000000000001`.
- Editing remote files: copy to a local scratch mirror (`scp docker-host:…`),
  edit, `scp` back, then `ssh docker-host "cd ~/CPI-fjl-<x> && git diff"`.
  Commit on YOUR branch with named paths only (`git add <paths>`; never `-A`).

## 10. Integration record (dev, 2026-12-02)

**Live on dev.** `feat/fjl-winair` (4 area merges + 3 small follow-ups) was
fast-forwarded into the live dev branch `feat/alert-rule-manager-dev`
(c75bf7a → c85054a, 28 commits). Merged tree = the trial tree that passed the
full API suite (348 passed / the 14 baseline failures) and tsc (13 baseline).

- Migration 050 stamped (`alembic upgrade head`; view + indexes were already
  applied by hand, both indexes valid).
- `api`, `worker`, `beat` recreated with `docker compose up -d --no-deps` (the
  only env difference was `CPI_ALERTS_TENANT_CODES`, now incl. FJL; images and
  pip freeze unchanged).
- Superset **restarted** for the ship loader (`_CPI_CRUISE_DASHBOARD_IDS =
  {2, 10}`). GOTCHA: git replaces `infra/superset_config.py` with a new inode
  and the single-file bind mount keeps the OLD file, so a gunicorn HUP reload
  is not enough — the container must restart. Verified: dash 10 embed serves
  the ship (sha 76445ab3b60f), dash 2 unchanged.
- Superset dev objects: dashboard 10 (uuid `0b5df813-f73d-4bfc-89ff-a45945404615`,
  embedded `4d787cb0-f24d-4bdd-864f-0a85cb705de1`), datasets 59/60, slices
  153-167. Backups: `/app/superset_home/fjl_dash10_backups/`, and in
  `~/CPI/dashboard_meta_backups/`: `superset_pre_fjl_dash10_20261202T194527_IST.db`,
  `superset_pre_fjl_restart_20261202T214309_IST.db`. Exact undo:
  `scripts/superset/fjl_dash10_provision.py --revert`.
- Alerts: FJL `tenant_feature.alerts` = true. Presets (set through the real
  API as FJL; 4 active, stops hidden):
  - undercut_position: rank 1, ignore gaps < 2 %, windows 00-07/08-14/15-30/31-45
  - service_gap: 3 days off sale, ≥ 4 observed, ≥ 1 operator, window 00-07
  - comp_price_move: ≥ 15 % and ≥ 10 (route currency), both ways, 00-07/08-14/15-30
  - comp_price_threshold: below **NOK 1,100** on Kristiansand↔Hirtshals (NOK),
    00-07 (Color Line's NOK floor has held at 1,110 for months — a quiet
    sentinel; never fired in history)
- Backfill: 51 pairs, 48 events (32 price moves, 12 service gaps, 4 undercuts),
  9 partial captures skipped by the per-feed guard; events older than the
  newest 5 pairs marked read → 0 unread (the newest 5 pairs raised nothing).
  Live `evaluate FJL` (05-22 vs 05-21): 0. Airline `evaluate` right after the
  deploy: 0 created for WM, DA, 5L, JY, PW, ALT (no re-fire).
- Row backups before writes: `~/CPI/db_backups/fjl_winair_golive_20261202T213553_IST/`
  (FJL tenant_feature + alert_rule rows, per-tenant event counts).
- Verified live as FJL (TestClient): /tabs (dash 10, nav true, 5 labels),
  /filter-config (Route 15 / Days Left 364 / Trip Type 3), /filter-params
  (hidden Operator dropped), /permalink (foreign tab 400), /available-dates
  (62, newest 2026-05-22), guest-token RLS (currency on ds 5/16/19/20/21/59/60,
  NOK default, ANDed with cap_date; USD 400), /cfl/price-points (1,997 NOK
  points on KRS↔HIR, single currency), history, alerts summary/routes/events.
  Visual check: local preview of the integrated web tree against the live API
  (read-only relay) and the real dash 10 — every tab, currency chip, sailing
  card, alerts feed/settings and the Pricing table render.

**Rollback (dev), smallest first:** (1) alerts off: FJL `tenant_feature.alerts`
= false. (2) UI: remove `fjl` from `CHROME_BY_TENANT` (tenantChrome.ts); put
'FJL' back in `KPI_ROW_TENANTS` and '3' out of `NO_CHART_VIEW_DASHBOARDS`
(DashboardViewerPage.tsx). (3) Superset: `DASHBOARDS["3"]` back to
superset_id 2 / uuid `fed83fe0-2080-4c00-b568-dfe150e64cd9` / embedded
`f22acf01-088c-4110-8be3-191bb4a44613`, drop its `hidden_filter_columns`.
Dash 10 can stay (unused) or be removed with `--revert`.

**Prod checklist (DONE 2026-12-03 — see §11 for the record):** prod Superset uuids
differ, so `DASHBOARDS["3"]` must carry prod's values; the id-keyed
`FJL_CURRENCY_COLUMN_BY_DATASET` (5/16/19/20/21) holds dev ids — confirm the
same datasets on prod or the currency RLS silently skips them; the provisioning
script's preflight checks dash 6's exact dev CSS/layout and aborts on drift;
050 builds its indexes CONCURRENTLY (run pre-swap via `compose run`, as 049);
every prod compose command needs `--env-file .env.prod` and `--no-deps`;
`.env.prod` `CPI_ALERTS_TENANT_CODES` += FJL; restart Superset after the
config lands (bind-mount inode gotcha above); web = image rebuild.

**Open follow-ups:** the airline fare-history sparkline (WM/DA/5L/JY/PW) never
loads — one-line fix in PriceDetailCard.tsx, needs owner approval because it
changes airline behaviour; sidebar selected-row contrast with Fjord Line red is
4.47:1 (shared sidebarSubItem.ts); Route (O&D) lists all 15 routes though 11
appear only in Monday captures (not date-scoped, same as WinAir); 'Consider
Increase' dominates Pricing Recommendations because Fjord Line's cheapest
car + 1 passenger fare is typically ~14 % (NOK/DKK) / ~29 % (EUR) below Color
Line's — a true reading, not a bug; one feed row (Fjord Line Hirtshals →
Kristiansand 2026-07-26 09:45, NOK 210 / DKK 171 with no vehicle part) shows
as a dip on the Avg_Fare line.

## 11. PROD record (2026-12-03)

**Live on prod 2026-12-03 01:27 IST (2026-12-02 19:57 UTC)**, owner-approved.
Prod branch `deploy/fjl-winair-20261202` @ 2b60152 (pushed to GitHub; parent
cc6f42c = the previous prod branch), three commits on prod's own lineage:

- 38dcbd5: the FJL payload (c75bf7a..927aa17, 48 files) as ONE three-way
  cherry-pick. The only textual conflict was the loader header in
  `infra/superset_config.py` (prod side kept; prod already inlines both gifs).
  Every prod-only file is byte-identical to cc6f42c: PWA set, Chart-View
  overlay, CORS, `%d-%m-%Y` parser, prod registry uuids,
  docker-compose.prod.yml, superset-patches, nginx.
- 8d85d5c: docs only (the prod alert-enablement steps under §10).
- 2b60152: prod values. `DASHBOARDS["3"]` → Superset **9** / uuid
  `1936e14d-166e-44c5-9667-53c70dc4d6af` / embedded
  `968d7a85-1ebb-4bb8-9910-ae31878c9faa`; `_CPI_CRUISE_DASHBOARD_IDS = {2, 9}`;
  the guest-token tests follow the registry value (64/64 pass).

Rehearsed in a scratch clone with two independent reviews (prod preservation,
FJL completeness) over 2 rounds, both "ship": tsc 13 baseline, prod web
Docker build OK, per-test results identical to the dev tip.

Steps, in order:
1. DB, pre-swap and additive: `vw_cfl_fjl_fares` + GRANT, then
   `ix_cfl_snap_fjl_history` built CONCURRENTLY (5.2 s; `ix_cfl_snap_fjl_grid`
   already existed with the identical definition). View and index md5 = dev.
2. Superset: `fjl_dash10_provision.py --backup / --apply / --verify` →
   dashboard **9** (prod's next free id), datasets 59/60 and slices 153-167
   (the same ids as dev), 8 filters; dev↔prod fingerprints identical. Backups:
   `/opt/cpi/superset_db_backups/fjl_dash9_pre_apply/` (pre-apply, 00:04 and
   00:05 IST) and `/opt/cpi/superset_db_backups/fjl_dash9_pre_restart/`
   (`superset.db.bak.20261203T012844_IST.pre_restart_fjl`).
3. Bundle → `git fetch` → plain `git checkout deploy/fjl-winair-20261202`.
   Prod's uncommitted 94-line `nginx/conf.prod/nginx.conf` edit was kept
   (never reset/stash/checkout -f in /opt/cpi).
4. Rollback tags: `cpi-api:rollback-fjl-20261203` (26212c8b) and
   `cpi-web:rollback-fjl-20261203` (d6642fcc). The old worker/beat image
   (cf30fa59, built from c35380f) was untagged and not inspectable, so
   worker/beat roll back to the api rollback tag (no worker code changed
   between c35380f and cc6f42c).
5. api = overlay build (`FROM cpi-api:rollback-fjl-20261203` + `COPY . .`) →
   9a10b257, pip freeze identical. Preflight via compose run: heads 050,
   current 049, pip check clean, new `/cfl/price-points` routes present, both
   form-data-key routes kept. web = `compose build web` → 5164374d
   (index-B6HCzxFC.js, 1,517,025 bytes; sw.js, manifest and icons present).
6. `.env.prod`: `CPI_ALERTS_TENANT_CODES` += FJL. Backup in
   `/opt/cpi/_backups/fjl_winair_golive_20261203T000948_IST/`, with the FJL
   tenant_feature and alert_rule rows and per-tenant event counts.
7. `alembic upgrade head` via compose run, pre-swap (049 → 050 in 2 s), then
   `up -d --no-deps api web worker beat` (15 s). api, worker and beat now run
   one image id, and all three see FJL in the alert list.
8. `docker restart cpi-superset-1` (listening again after 21 s). The live
   config shows `{2, 9}`; the dash 9 embed serves the ship, dash 2 the ship,
   and WM (dash 6) the airplane.
9. Alerts: the 4 presets were set through the API as FJL (the same values as
   dev, above), THEN the flag was switched on. Backfill 60 → 58 pairs
   (2026-10-04 … 12-02; 2 partial captures skipped by the per-feed guard): 28
   events, all marked read. 16 undercut events fell on 10-23/11-07 and 12
   price moves on 10-23, the simulation's busiest captures; service gaps
   cluster in June, so none fell in this window. The latest-pair dry run
   created 0 events. Airline event counts are unchanged (5L 216, ALT 16,
   DA 39, JY 513, PW 380, WM 874), and the 20:03 UTC beat sweep created 0.

Verified: an API snapshot of 7 tenants × 7 registry keys × 5 endpoints,
before and after, changed only on FJL|3 (tabs, filter-config, charts and
guest-token); the access grid is unchanged. As FJL:
- dash 9 with 5 tabs; filters Route 15 / Days Left 450 / Trip Type 3; 15 charts;
- 330 dates (2026-01-01 … 12-02);
- currency RLS on ds 5/16/19/20/21/59/60 (NOK default, DKK honoured, USD 400);
- price-points: 2,058 NOK points on 12-02 (Fjord Line 1,171 / Color Line 887), plus history;
- 12 alert route-markets.

Superset `--check-charts` with a real FJL guest token: 15/15 charts return
data, each in exactly one currency (NOK).

Visible change for prod FJL users: FJL no longer has the Chart-view toggle (and
its prod-only date overlay), the same as WinAir; KPI tiles are hidden; the date
chip and the NOK/DKK/EUR chip replace the old date/currency row.

**Prod rollback, smallest first:**
1. Alerts off: set FJL `tenant_feature.alerts` = false. Optionally also drop
   FJL from `.env.prod` and recreate worker and beat.
2. FJL back on dash 2: restore 2b60152's registry hunk to superset_id 2 /
   `fed83fe0-2080-4c00-b568-dfe150e64cd9` /
   `f22acf01-088c-4110-8be3-191bb4a44613` (these are prod's dash 2 uuids too),
   then rebuild the api with the overlay recipe.
3. Full code rollback:
   - With the CURRENT image, run `alembic stamp 049` via compose run.
   - `docker tag cpi-api:rollback-fjl-20261203 cpi-api:latest`, and the same for web.
   - Plain `git checkout deploy/user-delete-history-20261022`.
   - Restore `.env.prod` from the backup.
   - `up -d --no-deps api web worker beat`, then `docker restart cpi-superset-1`.
   The view, indexes and dash 9 are additive and can stay, or be removed with
   `DROP INDEX CONCURRENTLY ix_cfl_snap_fjl_history; DROP VIEW vw_cfl_fjl_fares;`
   and `fjl_dash10_provision.py --revert`.

## 12. Date range fix (2026-12-03)

Owner report: "the date range filter is not working properly". Reproduced in a
browser on dev and confirmed by four read-only audits (prod + dev chart matrix,
frontend flow, Superset definitions). The RLS plumbing itself was fine: every
FJL chart honours the window on both envs. What was broken:

1. **The picker** (shared by every tenant). DateFilterToggle committed each
   change of the native From/To inputs at once. Chrome emits `''` for a
   half-cleared date and `0002-..`, `0020-..`, `0202-..` while a year is typed,
   so one typed date re-embedded the dashboard ~6 times; `''` minted an
   UNSCOPED token (all capture dates, chip "—"); From > To got HTTP 400 and the
   whole dashboard became "Backend error: API 400 ...".
   Fix: From/To edit a draft; **Apply** (or Enter) commits it only when
   `customRangeProblem()` passes (both dates complete with a year >= 2000,
   From <= To, at least one capture inside - ends may reach past the captured
   span, as presets do on a young tenant); an always-mounted live message says
   why not, or "Press Apply"; min/max on the inputs are advisory; rows wrap so
   Apply stays reachable at phone width; focus returns to To after Apply; a
   click outside the popover applies a valid draft, Escape cancels. Presets and
   the Single/Range toggle still apply at once (and seed the inputs in the same
   event); "Custom range" is UI-only and shows while edits are pending; a preset
   label needs the applied range to end at the newest capture. Backstop in
   `handleDateFilterChange`: incomplete/reversed ranges and no-op re-picks never
   reach the embed.
2. **Page-load race** (shared). A section opened straight away (reload, `?tab=`
   link, dashboard switch) could mint its guest token before /available-dates
   answered (~1.3 s on prod) - no cap_date, all captures, under a chip naming
   one day - and nothing re-embedded. Dev logs: 23 of 79 FJL guest-token calls
   in 72 h had no date. Fix: the embed effect waits for this dashboard's dates
   (`datesReadyForRef` / `embedAwaitingDatesRef`) and the dates effect re-runs
   it through its own counter (`datesArrived`, so Chart view is not reloaded).
   ALT's KPI row now reads the newest capture inside a range (`pricesCapDate`),
   not the raw range end.
3. **Latest Prices on a range (FJL)**: the panel pinned the window's newest day,
   which for 9 of FJL's 13 NOK routes (captured on Mondays only) has no fares.
   `/api/v1/cfl/price-points` now takes `cap_date_from`/`cap_date_to` and
   resolves EACH route on its own: the newest capture in the window with fares
   for that route + currency (one indexed MAX per route, < 20 ms on prod), its
   points read on that day; only a route the optional filters (trip types,
   operators, days left, departure window) leave empty is searched again, with
   them, before that day (a filtered MAX can cost up to 2 s on prod, so it is
   never the first step). `route_cap_dates` names each route's day, `cap_date`
   is the newest; `trip_type` accepts CSV. The panel sends the window, every
   trip type and days left, shows "capture D" or "captures A ... B" (per-route
   tooltip), and keeps pinned cards and zoom when only the window changes.
   Airline tenants unchanged.
4. **Charts ignoring the chip** (not FJL): datasets added by the 2026-09-01
   parity work were never put in `TENANT_CAPDATE_ONLY_TABLES` - every PW chart
   (ds51-55, slices 136-147), JY slices 148-150 (ds56-58) and WM slice 110
   (ds38) summed every capture whatever the date. All nine listed; verified
   with real tokens and all 37 charts on dashboards 3/1/6 (HTTP 200, scoped to
   one capture). PW velocity exists for fewer days than fares (prod 318 of
   438, every recent day has it), so on an old fare-only day that chart is now
   empty, as JY's already is. Guarded by `tests/routers/test_capdate_rls_coverage.py`.

**Not changed (owner decision):** a range still means "every capture in the
window" in the Superset sections (same design as WinAir; far more visible on
FJL's daily captures): the Pricing Recommendations table repeats each sailing
once per capture and stops at 500 rows, Summary / Fare Count count rows per
capture, the 500-row Avg / Min-Max tables drop rows, the travel-date axis label
has no year, and Fare Trend by Cap Date is one point per line on a single day.

**Dev:** live 2026-12-03 (Vite HMR + uvicorn reload). PROD: live 2026-12-03 06:48 UTC (12:18 IST) as deploy/daterange-fix-20261203 @ c5f0b11 (one cherry-pick of 9c80af3 onto 2b60152; prod-only code intact). Images: api 0a7c2979 (overlay, pip identical), web 09ca0eb8 (index-CHPPPcXZ.js); rollback tags cpi-api:rollback-daterange-20261203 (9a10b257) and cpi-web:rollback-daterange-20261203 (5164374d). Verified on prod: every tenant dashboard dataset now carries the date rule (PW 51-55, JY 56-58, WM 38 added; FJL/ALT/DA/5L unchanged); Latest Prices Bergen-Hirtshals Last 7 days -> Monday 2026-11-30, 468 fares (single day 2026-12-02: 0); PW charts that summed 438 captures (10-165 s each) are now scoped to one day.

**Review:** two independent review rounds (frontend logic, Latest Prices
contract, other tenants; then a behaviour harness + API/perf re-check). Every
confirmed finding was fixed before prod. Dev commit 9c80af3 (10 files); tests:
148 API tests pass on both trees, `tsc` 13 baseline errors on both.

**Rollback:** the change is code-only (no migration, no Superset or DB object
touched). Dev: `git revert 9c80af3`. Prod:
`docker tag cpi-api:rollback-daterange-20261203 cpi-api:latest` and
`docker tag cpi-web:rollback-daterange-20261203 cpi-web:latest`, plain
`git checkout deploy/fjl-winair-20261202`, then
`docker compose -p cpi --env-file .env.prod -f docker-compose.prod.yml up -d --no-deps api web worker beat`.
The old API ignores the new optional query params, so the order does not
matter.

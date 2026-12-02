"""FJL (Fjord Line) alert-tuning simulator — DRY RUN ONLY.

Runs the REAL evaluator handlers over every consecutive pair of FJL's complete
captures with the state ledger and the event sink replaced by in-memory dicts.
Reads vw_cfl_fjl_fares through the real ferry loaders; writes NOTHING (no
alert_event rows, no rule rows, no tenant_feature change — the session is
rolled back).

FJL specifics vs the airline harnesses (wm_/pw_/da_tuning_sim.py):
  * grain is the ROUTE-MARKET — "Kristiansand-Hirtshals (NOK)" — so one rival
    price change on a crossing sold in three currencies can surface as up to
    three events (NOK, DKK and EUR points of sale). Every scenario reports
    events per capture AND distinct crossings, so that multiplier is visible;
  * daily captures 2026-01-01..2026-02-20 and 2026-05-03..2026-05-22 with
    holes; a pair whose captures are more than MAX_GAP_DAYS apart (the
    Feb->May jump, 05-07->05-14) is reported but kept OUT of the steady-state
    average, because a ten-week jump is not what a daily feed produces;
  * which captures are complete is decided by the evaluator's OWN guard
    (evaluator._complete_captures — for a ferry tenant the per-feed check), so
    the pairs simulated are exactly the pairs a backfill would evaluate. Nine
    of the 62 dev captures drop at least one daily feed and are skipped;
  * stops_disadvantage does not exist for a ferry feed (no stop counts), so the
    four FJL families are simulated: undercut_position, service_gap,
    comp_price_move, comp_price_threshold;
  * money floors are in the ROUTE'S OWN currency (NOK, DKK or EUR) — nothing
    is converted, so a single min_abs_move is stricter on EUR markets than on
    NOK/DKK ones; scenarios show the effect.

Usage (inside cpi-api-1, once the alerts code is deployed at /app):
  docker exec -e PYTHONPATH=/app cpi-api-1 python /tmp/fjl_tuning_sim.py
Before deployment, point PYTHONPATH at a copy of the branch's apps/api.
"""
import json
import statistics
from collections import Counter

from sqlalchemy import text

from app.core.database import SessionLocal
from app.services.alerts import evaluator, queries as q, runner
from app.services.alerts.evaluator import EvalSummary, LoadedRule
from app.services.alerts.presets import get_preset, preset_supported

CODE = "FJL"
MAX_GAP_DAYS = 3

# ── in-memory ledger + sink (nothing reaches alert_event) ────
STATE: dict = {}
CUR_EVENTS: list = []


def fake_last_emitted_state(db, tenant_id, scope_key, before):
    return STATE.get(scope_key)


def fake_emit(db, summary, dry_run, *, severity, message, payload,
              delivery_status="delivered", **kw):
    st = payload.get("state")
    if st is not None:
        STATE[kw["scope_key"]] = st
    if delivery_status == "delivered":
        summary.events_created += 1
        CUR_EVENTS.append({
            "scope": kw["scope_key"],
            "state": st,
            "window": payload.get("window"),
            "route": payload.get("route"),
            "currency": payload.get("currency"),
            "competitor": payload.get("competitor"),
            "direction": payload.get("direction"),
            "delta_pct": payload.get("delta_pct"),
            "message": message,
        })
    else:
        summary.events_suppressed_delivery += 1


q.last_emitted_state = fake_last_emitted_state
evaluator._emit = fake_emit

_real_load_capture = q.load_capture
_real_load_service = q.load_service_capture
_CAP_MEMO: dict = {}
_SVC_MEMO: dict = {}


def memo_load_capture(db, code, cap):
    if cap not in _CAP_MEMO:
        _CAP_MEMO[cap] = _real_load_capture(db, code, cap)
    return _CAP_MEMO[cap]


def memo_load_service(db, code, cap):
    if cap not in _SVC_MEMO:
        _SVC_MEMO[cap] = _real_load_service(db, code, cap)
    return _SVC_MEMO[cap]


q.load_capture = memo_load_capture
q.load_service_capture = memo_load_service

W1 = ["00-07"]
W2C = ["00-07", "08-14"]
W3 = ["00-07", "08-14", "15-30"]
W4 = ["00-07", "08-14", "15-30", "31-45"]
W6 = ["00-07", "08-14", "15-30", "31-45", "46-60", "61-90"]

NOK_ALL = ["Kristiansand-Hirtshals (NOK)", "Hirtshals-Kristiansand (NOK)",
           "Larvik-Hirtshals (NOK)", "Hirtshals-Larvik (NOK)"]
NOK_H2H = ["Kristiansand-Hirtshals (NOK)", "Hirtshals-Kristiansand (NOK)"]
EUR_H2H = ["Kristiansand-Hirtshals (EUR)", "Hirtshals-Kristiansand (EUR)"]

# The recommendation: exactly the PATCH body each FJL preset row would get
# (PATCH /api/v1/alerts/rules/<rule_key>). Simulated below with the same
# handlers, so its numbers are measured, not estimated. The price line stays
# OFF: a line is a commercial decision, and none of the lines tried below
# would have fired outside the Feb->May jump (Color Line's cheapest fares sat
# at NOK 1,110 / DKK 985 / EUR 99.20-124 for the whole history).
RECOMMENDED = {
    "undercut_position": {"is_active": True, "condition": {
        "max_rank": 1, "min_gap_pct": 2.0, "notify_on_recovery": True,
        "windows": W4}},
    "service_gap": {"is_active": True, "condition": {
        "min_gap_days": 3, "min_days_observed": 4, "min_competitors": 1,
        "include_sold_out": True, "notify_on_recovery": True, "windows": W1}},
    "comp_price_move": {"is_active": True, "condition": {
        "move_pct": 15.0, "min_abs_move": 10.0, "direction": "both",
        "windows": W3}},
    "comp_price_threshold": {"is_active": False},
}

SCENARIOS = [
    # ── the recommended set, first ──
    ("REC undercut_position", "undercut_position", RECOMMENDED["undercut_position"]["condition"]),
    ("REC service_gap",       "service_gap",       RECOMMENDED["service_gap"]["condition"]),
    ("REC comp_price_move",   "comp_price_move",   RECOMMENDED["comp_price_move"]["condition"]),
    # ── comp_price_move (stateless per pair) ──
    ("move preset 10%/5 w3",       "comp_price_move", {"move_pct": 10.0, "min_abs_move": 5.0,   "windows": W3}),
    ("move 10/10 w6",              "comp_price_move", {"move_pct": 10.0, "min_abs_move": 10.0,  "windows": W6}),
    ("move 15/10 w4",              "comp_price_move", {"move_pct": 15.0, "min_abs_move": 10.0,  "windows": W4}),
    ("move 20/10 w3",              "comp_price_move", {"move_pct": 20.0, "min_abs_move": 10.0,  "windows": W3}),
    ("move 20/10 w2close",         "comp_price_move", {"move_pct": 20.0, "min_abs_move": 10.0,  "windows": W2C}),
    ("move 15/50 w3",              "comp_price_move", {"move_pct": 15.0, "min_abs_move": 50.0,  "windows": W3}),
    ("move 15/100 w3",             "comp_price_move", {"move_pct": 15.0, "min_abs_move": 100.0, "windows": W3}),
    ("move 15/10 w3 NOK-only",     "comp_price_move", {"move_pct": 15.0, "min_abs_move": 10.0,  "windows": W3, "routes": NOK_ALL}),
    ("move 25/10 w3",              "comp_price_move", {"move_pct": 25.0, "min_abs_move": 10.0,  "windows": W3}),
    # ── undercut_position (edge-triggered) ──
    ("uc preset gap1 w3",          "undercut_position", {"min_gap_pct": 1.0, "windows": W3}),
    ("uc gap1 w6",                 "undercut_position", {"min_gap_pct": 1.0, "windows": W6}),
    ("uc gap0 w6",                 "undercut_position", {"min_gap_pct": 0.0, "windows": W6}),
    # ── service_gap (edge-triggered) ──
    ("sg preset g3/obs4 w1",       "service_gap", {"min_gap_days": 3, "windows": W1}),
    ("sg g2 w1",                   "service_gap", {"min_gap_days": 2, "windows": W1}),
    ("sg g3 w2close",              "service_gap", {"min_gap_days": 3, "windows": W2C}),
    ("sg g3 w3",                   "service_gap", {"min_gap_days": 3, "windows": W3}),
    ("sg g4 w3",                   "service_gap", {"min_gap_days": 4, "windows": W3}),
    ("sg g3 w1 no-closed",         "service_gap", {"min_gap_days": 3, "windows": W1, "include_sold_out": False}),
    # ── comp_price_threshold (edge-triggered; one currency per line) ──
    ("th <NOK1000 w1 NOK h2h",     "comp_price_threshold", {"value": 1000.0, "operator": "below", "currency": "NOK", "windows": W1, "routes": NOK_H2H}),
    ("th <NOK1100 w2close NOK h2h", "comp_price_threshold", {"value": 1100.0, "operator": "below", "currency": "NOK", "windows": W2C, "routes": NOK_H2H}),
    ("th <EUR100 w1 EUR h2h",      "comp_price_threshold", {"value": 100.0, "operator": "below", "currency": "EUR", "windows": W1, "routes": EUR_H2H}),
]


def _crossing(route: str | None) -> str | None:
    """'Kristiansand-Hirtshals (NOK)' -> 'Kristiansand-Hirtshals'."""
    return route.rsplit(" (", 1)[0] if route else None


def _first_live(db, tenant_id, rule, handler, pair) -> int:
    """Events the newest pair raises from an empty ledger (state saved/restored)."""
    saved = dict(STATE)
    saved_events = list(CUR_EVENTS)
    STATE.clear()
    CUR_EVENTS.clear()
    prev_cap, cur_cap = pair
    cur, prev = evaluator._load_pair(db, CODE, cur_cap, prev_cap, [rule.preset_key])
    summary = EvalSummary(tenant_code=CODE, cap_date=cur_cap,
                          prev_cap_date=prev_cap, mode="preview")
    handler(db, tenant_id, rule, cur, prev, summary, "preview", True)
    STATE.clear()
    STATE.update(saved)
    CUR_EVENTS.clear()
    CUR_EVENTS.extend(saved_events)
    return summary.events_created


def main():
    db0 = SessionLocal()
    try:
        tenant_id = str(db0.execute(
            text("SELECT id FROM tenant WHERE upper(slug) = :c"), {"c": CODE}).scalar())
    finally:
        db0.close()

    out = []
    with runner.tenant_session(tenant_id) as db:
        caps_desc = q.recent_cap_dates(db, CODE, limit=400)
        counts = q.capture_row_counts(db, CODE, caps_desc)
        med = statistics.median(counts.values())
        # The evaluator's own guard, so these are the pairs a backfill would
        # evaluate (a ferry capture that dropped a daily feed is skipped even
        # when its row count clears the floor).
        good, dropped = evaluator._complete_captures(db, CODE, sorted(caps_desc))
        pairs = list(zip(good[:-1], good[1:]))
        steady_mask = [(cur - prev).days <= MAX_GAP_DAYS for prev, cur in pairs]
        long_gaps = [f"{p}->{c}" for (p, c), ok in zip(pairs, steady_mask) if not ok]

        header = {
            "tenant": CODE, "captures": len(caps_desc), "complete": len(good),
            "pairs": len(pairs), "steady_pairs": sum(steady_mask),
            "first": str(good[0]), "last": str(good[-1]),
            "median_rows": med, "dropped_incomplete": [str(d) for d in dropped],
            "long_gap_pairs_excluded_from_steady": long_gaps,
        }

        for label, rule_key, overrides in SCENARIOS:
            assert preset_supported(rule_key, "cfl"), rule_key
            preset = get_preset(rule_key)
            condition = preset.validate_condition({**preset.defaults(), **overrides})
            rule = LoadedRule(id="00000000-0000-0000-0000-000000000000",
                              rule_key=rule_key, preset_key=rule_key,
                              name=preset.name, severity=preset.severity_default,
                              condition=condition)
            handler = evaluator._DISPATCH[rule_key]

            STATE.clear()
            per_pair = []
            all_events = []
            groups = []
            for prev_cap, cur_cap in pairs:
                CUR_EVENTS.clear()
                cur, prev = evaluator._load_pair(db, CODE, cur_cap, prev_cap, [rule_key])
                summary = EvalSummary(tenant_code=CODE, cap_date=cur_cap,
                                      prev_cap_date=prev_cap, mode="preview")
                handler(db, tenant_id, rule, cur, prev, summary, "preview", True)
                per_pair.append(summary.events_created)
                groups.append(summary.groups_evaluated)
                for e in CUR_EVENTS:
                    e["cap"] = str(cur_cap)
                all_events.extend(CUR_EVENTS)

            # The first pair is the "first fire" (ledger empty) for the
            # edge-triggered families; steady state excludes it and the
            # long-gap pairs.
            steady = [n for i, (n, ok) in enumerate(zip(per_pair, steady_mask))
                      if ok and i > 0]
            caps_with = sum(1 for n in steady if n)
            crossing_caps = Counter(
                (e["cap"], _crossing(e["route"]), e.get("competitor"), e["window"])
                for e in all_events)
            out.append({
                "scenario": label,
                "rule": rule_key,
                "first_fire": per_pair[0],
                # What the FIRST live evaluate would raise: the newest pair
                # against an empty ledger (FJL has no alert_event rows yet).
                "first_live_run": _first_live(db, tenant_id, rule, handler,
                                              pairs[-1]),
                "events_total": sum(per_pair),
                "steady_total": sum(steady),
                "steady_avg_per_capture": round(sum(steady) / max(len(steady), 1), 2),
                "steady_max_per_capture": max(steady) if steady else 0,
                "steady_captures_with_any": f"{caps_with}/{len(steady)}",
                "long_gap_events": sum(n for n, ok in zip(per_pair, steady_mask) if not ok),
                "groups_per_capture": round(statistics.mean(groups), 1),
                "by_currency": dict(Counter(e["currency"] for e in all_events)),
                "by_window": dict(Counter(e["window"] for e in all_events)),
                "by_state": dict(Counter(e["state"] for e in all_events if e["state"])),
                # How many distinct (capture, crossing, competitor, window)
                # facts the events represent: events / this = the per-market
                # multiplier.
                "distinct_crossing_facts": len(crossing_caps),
                "busiest_captures": Counter(e["cap"] for e in all_events).most_common(4),
                # Scopes sitting in the alerting state after the last pair
                # (for a price line: on the operator's side of the line).
                "bad_state_now_n": sum(1 for v in STATE.values()
                                       if v in ("undercut", "gap")
                                       or v == condition.get("operator")),
                "example": all_events[0]["message"] if all_events else None,
            })
        db.rollback()

    rec = {r["rule"]: r for r in out if r["scenario"].startswith("REC ")}
    recommended = {
        key: {
            "patch": body,
            "first_live_run": rec[key]["first_live_run"] if key in rec else 0,
            "steady_avg_per_capture": rec[key]["steady_avg_per_capture"] if key in rec else 0,
            "steady_max_per_capture": rec[key]["steady_max_per_capture"] if key in rec else 0,
            "backfill_all_pairs": rec[key]["events_total"] if key in rec else 0,
        }
        for key, body in RECOMMENDED.items()
    }
    print(json.dumps({"header": header, "recommended": recommended, "results": out},
                     indent=1, default=str))


if __name__ == "__main__":
    main()

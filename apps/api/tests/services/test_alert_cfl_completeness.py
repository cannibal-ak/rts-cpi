"""The ferry (FJL) completeness guard — per FEED, not per row — and its gating.

A ferry scrape goes partial by dropping whole feeds (crossing x point-of-sale
currency x operator), and Monday's wide file pads the row count with
Monday-only routes and cruises. The airline row-count floor cannot see either,
so evaluator.is_complete / choose_baseline / _complete_captures judge a ferry
capture by its REGULAR feeds instead (evaluator._cfl_judge). Airline tenants
must never reach that code.

Three layers:
  * _cfl_judge on hand-built feed maps (no DB);
  * the airline guard with every query stubbed — byte-identical verdicts, and
    the ferry query is never called;
  * the real FJL captures on the dev DB (skipped when they are not present):
    2026-02-02 (a Monday that lost five daily feeds yet cleared the row floor)
    is refused, 2026-02-03 bridges to 2026-02-01, and over the whole history
    exactly the nine captures with a dropped feed are skipped.

Run (throwaway copy inside cpi-api-1):
    pytest tests/services/test_alert_cfl_completeness.py -q
"""
from datetime import date, timedelta

import pytest

from app.services.alerts import evaluator, queries as q
from app.services.alerts.evaluator import EvalSummary, _cfl_judge

DAILY = [(o, d, c, op)
         for o, d in (("K", "H"), ("H", "K"), ("L", "H"), ("H", "L"))
         for c in ("NOK", "DKK", "EUR")
         for op in (("Fjord Line", "Color Line") if "L" not in (o, d) else ("Color Line",))]
MONDAY_ONLY = [("B", "H", c, "Fjord Line") for c in ("NOK", "DKK", "EUR")] + \
              [("Ki", "O", c, "Color Line") for c in ("NOK", "DKK", "EUR")]
D0 = date(1999, 3, 1)          # a Monday


def _feeds(n_days=11, rows=450, monday_rows=1000):
    out = {}
    for i in range(n_days):
        d = D0 + timedelta(days=i)
        cap = {k: rows for k in DAILY}
        if d.weekday() == 0:
            cap.update({k: monday_rows for k in MONDAY_ONLY})
        out[d] = cap
    return out


def test_regular_daily_and_wide_monday_are_complete():
    feeds = _feeds()
    days = sorted(feeds)
    assert len(DAILY) == 18
    ok, rows, floor, missing = _cfl_judge(feeds, days[:10], days[7])    # a Monday
    assert ok and missing == [] and rows == 18 * 450
    ok, *_ = _cfl_judge(feeds, days[:10], days[3])                       # a Thursday
    assert ok


def test_padded_monday_missing_feeds_is_refused():
    feeds = _feeds()
    days = sorted(feeds)
    monday = days[7]
    for k in DAILY[:5]:
        del feeds[monday][k]
    total = sum(feeds[monday].values())
    totals = sorted(sum(feeds[d].values()) for d in days[:10])
    # The airline floor would have admitted it: the Monday-only rows pad it.
    assert total >= evaluator.COMPLETENESS_RATIO * totals[len(totals) // 2]
    ok, rows, floor, missing = _cfl_judge(feeds, days[:10], monday)
    assert not ok and missing == sorted(DAILY[:5])
    assert rows == 13 * 450


def test_one_dropped_feed_is_refused():
    feeds = _feeds()
    days = sorted(feeds)
    del feeds[days[9]][DAILY[4]]
    ok, rows, floor, missing = _cfl_judge(feeds, days[:9], days[9])
    assert not ok and missing == [DAILY[4]] and rows >= floor


def test_thin_core_is_refused_and_monday_only_feeds_never_vote():
    feeds = _feeds()
    days = sorted(feeds)
    feeds[days[9]] = {k: 150 for k in DAILY}                 # every feed, 1/3 rows
    ok, rows, floor, missing = _cfl_judge(feeds, days[:9], days[9])
    assert not ok and missing == [] and rows < floor
    # a weekday without the Monday-only feeds is not "missing" them
    ok, _r, _f, missing = _cfl_judge(feeds, days[:9], days[8])
    assert ok and not any(k in MONDAY_ONLY for k in missing)


def test_nothing_to_judge_against_is_complete():
    assert _cfl_judge({D0: {DAILY[0]: 5}}, [], D0)[0] is True
    assert _cfl_judge({}, [D0], D0)[0] is True


def test_feed_that_ends_for_good_heals_and_backfill_agrees_with_live(monkeypatch):
    feeds = _feeds(n_days=30)
    days = sorted(feeds)
    ended = DAILY[7]
    for d in days[15:]:                      # the feed is gone from day 15 on
        del feeds[d][ended]
    feeds[days[22]].pop(DAILY[0])            # plus one ordinary dropout

    def recent(db, code, limit=400, before=None):
        xs = sorted((c for c in days if before is None or c < before), reverse=True)
        return xs[:limit]

    monkeypatch.setattr(q, "recent_cap_dates", recent)
    monkeypatch.setattr(q, "cfl_feed_row_counts",
                        lambda db, code, ds: {d: feeds[d] for d in ds if d in feeds})
    live = [d for d in days[5:] if not evaluator.is_complete(None, "FJL", d)[0]]
    # refused while the ended feed is still "regular" (4 captures), then healed
    assert live == days[15:19] + [days[22]]
    keep, skip = evaluator._complete_captures(None, "FJL", days[5:])
    assert skip == live and keep == [d for d in days[5:] if d not in live]


def test_capture_with_no_crossing_rows_is_never_trusted(monkeypatch):
    # A cruise-only file: the day exists in the view but carries no row in the
    # loaders' scope, so cfl_feed_row_counts has no entry for it at all.
    feeds = _feeds(n_days=14)
    days = sorted(feeds)
    del feeds[days[12]]

    def recent(db, code, limit=400, before=None):
        xs = sorted((c for c in days if before is None or c < before), reverse=True)
        return xs[:limit]

    monkeypatch.setattr(q, "recent_cap_dates", recent)
    monkeypatch.setattr(q, "cfl_feed_row_counts",
                        lambda db, code, ds: {d: feeds[d] for d in ds if d in feeds})
    assert evaluator.is_complete(None, "FJL", days[12])[0] is False
    s = EvalSummary(tenant_code="FJL")
    assert evaluator.choose_baseline(None, "FJL", days[13], s) == days[11]
    assert s.captures_skipped_incomplete == 1
    keep, skip = evaluator._complete_captures(None, "FJL", days[2:])
    assert skip == [days[12]]


# ── airline tenants never reach the ferry guard ──────────────

@pytest.fixture
def airline_stubs(monkeypatch):
    caps = [D0 + timedelta(days=i) for i in range(12)]
    counts = {c: 16000 for c in caps}
    counts[caps[5]] = 9600                                   # a DA-style partial day

    def recent(db, code, limit=400, before=None):
        xs = sorted((c for c in caps if before is None or c < before), reverse=True)
        return xs[:limit]

    monkeypatch.setattr(q, "recent_cap_dates", recent)
    monkeypatch.setattr(q, "capture_row_counts",
                        lambda db, code, ds: {d: counts[d] for d in ds if d in counts})
    monkeypatch.setattr(q, "capture_row_counts_since",
                        lambda db, code, since: {d: n for d, n in counts.items() if d >= since})

    def boom(*_a, **_k):
        raise AssertionError("airline path reached the ferry feed query")

    monkeypatch.setattr(q, "cfl_feed_row_counts", boom)
    return caps


@pytest.mark.parametrize("code", ["DA", "WM", "5L", "JY", "PW", "ALT"])
def test_airline_guard_is_the_row_count_floor(airline_stubs, code):
    caps = airline_stubs
    assert evaluator.is_complete(None, code, caps[5]) == (False, 9600, 16000 * 0.70)
    assert evaluator.is_complete(None, code, caps[6]) == (True, 16000, 16000 * 0.70)
    s = EvalSummary(tenant_code=code)
    assert evaluator.choose_baseline(None, code, caps[6], s) == caps[4]
    assert s.captures_skipped_incomplete == 1
    keep, skip = evaluator._complete_captures(None, code, caps)
    assert skip == [caps[5]] and keep == [c for c in caps if c != caps[5]]


# ── the real FJL captures (dev DB) ───────────────────────────

FJL_CODE = "FJL"
NINE = [date(2026, 1, 7), date(2026, 1, 9), date(2026, 1, 11), date(2026, 2, 2),
        date(2026, 2, 4), date(2026, 2, 10), date(2026, 2, 11), date(2026, 2, 17),
        date(2026, 2, 20)]


@pytest.fixture
def fjl_db(db_session):
    have = set(q.recent_cap_dates(db_session, FJL_CODE, limit=400))
    need = set(NINE) | {date(2026, 2, 1), date(2026, 2, 3), date(2026, 5, 18)}
    if not need <= have:
        pytest.skip("FJL dev captures 2026-01..05 not present in this DB")
    return db_session


def test_fjl_padded_monday_is_refused_and_bridged(fjl_db):
    monday = date(2026, 2, 2)
    # The airline floor admits it (Monday-only rows pad the count) ...
    recent = q.recent_cap_dates(fjl_db, FJL_CODE, limit=11, before=monday)[:10]
    totals = sorted(q.capture_row_counts(fjl_db, FJL_CODE, recent).values())
    own = q.capture_row_counts(fjl_db, FJL_CODE, [monday])[monday]
    assert own >= evaluator.COMPLETENESS_RATIO * totals[len(totals) // 2]
    # ... the ferry guard does not, and the next day bridges past it.
    assert evaluator.is_complete(fjl_db, FJL_CODE, monday)[0] is False
    s = EvalSummary(tenant_code=FJL_CODE)
    assert evaluator.choose_baseline(fjl_db, FJL_CODE, date(2026, 2, 3), s) == date(2026, 2, 1)
    assert s.captures_skipped_incomplete == 1


def test_fjl_wide_monday_and_dropout_day(fjl_db):
    assert evaluator.is_complete(fjl_db, FJL_CODE, date(2026, 5, 18))[0] is True
    assert evaluator.is_complete(fjl_db, FJL_CODE, date(2026, 1, 9))[0] is False
    note = evaluator._cfl_incomplete_note(fjl_db, FJL_CODE, date(2026, 1, 9))
    assert "1 regular feed(s) missing: Hirtshals-Kristiansand EUR Color Line" in note


def test_fjl_backfill_skips_exactly_the_dropout_captures(fjl_db):
    caps = sorted(q.recent_cap_dates(fjl_db, FJL_CODE, limit=400))
    caps = [c for c in caps if date(2026, 1, 1) <= c <= date(2026, 5, 22)]
    keep, skip = evaluator._complete_captures(fjl_db, FJL_CODE, caps)
    assert skip == NINE
    assert len(keep) == len(caps) - len(NINE)

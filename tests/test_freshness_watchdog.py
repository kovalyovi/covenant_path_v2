"""
Offline tests for the freshness watchdog (migration 0069 + scripts/freshness_watchdog.py).

The Nov 2026 outage: the daily sync died in CI for ~3 weeks before daily_sync.py ever
ran, so every in-script alert was unreachable and data froze silently. The watchdog is
independent of the sync; these pin its contract:

  * a unit is stale after ONE missed daily update, alertable at TWO in a row;
  * "missed" is counted in ET due-dates (a run before today's due hour doesn't count
    today; a same-day sync is never stale; never-synced always alerts);
  * the alert is claimed ONCE per streak and re-arms after a fresh sync;
  * units of paused / uncredentialed stakes never reach evaluation (loader-level —
    covered here via evaluate() inputs only; the SQL filter is exercised live).

Run: python -m pytest tests/test_freshness_watchdog.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import scripts.freshness_watchdog as wd

ET = ZoneInfo("America/New_York")


def _et(y=2026, m=12, d=7, h=16) -> datetime:
    return datetime(y, m, d, h, 0, tzinfo=ET)


def _row(last, **kw):
    r = {"unit_id": "u1", "unit_number": 127833, "unit_name": "Cary 1st Ward",
         "stake_id": "s1", "stake_unit": 503991, "stake_name": "Raleigh Stake",
         "last_synced_at": last, "due_hour": 7, "members": 24}
    r.update(kw)
    return r


# --- missed_days ----------------------------------------------------------------------------


def test_synced_today_is_never_stale():
    assert wd.missed_days(_et(d=7, h=8), _et(d=7, h=16), 7) == 0


def test_synced_yesterday_before_due_not_yet_missed():
    assert wd.missed_days(_et(d=6, h=8), _et(d=7, h=6), 7) == 0


def test_one_missed_day_after_due():
    assert wd.missed_days(_et(d=6, h=8), _et(d=7, h=16), 7) == 1


def test_two_missed_days_is_the_alert_threshold():
    assert wd.missed_days(_et(d=5, h=8), _et(d=7, h=16), 7) == 2
    assert wd.missed_days(_et(d=5, h=8), _et(d=8, h=16), 7) == 3


def test_twenty_days_stale():
    assert wd.missed_days(_et(d=17, h=14) .replace(month=11), _et(d=7, h=16), 7) == 20


def test_custom_due_hour_respected():
    # due 21:00: at 16:00 the same-day window hasn't opened yet.
    assert wd.missed_days(_et(d=6, h=22), _et(d=7, h=16), 21) == 0
    assert wd.missed_days(_et(d=6, h=22), _et(d=7, h=22), 21) == 1


def test_never_synced_is_maximally_stale():
    assert wd.missed_days(None, _et(), 7) >= 2


def test_utc_timestamps_convert_to_et_dates():
    # 2026-12-07 04:30 UTC = 2026-12-06 23:30 ET → last ET date is Dec 6.
    last = datetime(2026, 12, 7, 4, 30, tzinfo=timezone.utc)
    assert wd.missed_days(last, _et(d=7, h=16), 7) == 1


def test_naive_timestamp_treated_as_et():
    naive = datetime(2026, 12, 5, 8, 0)
    assert wd.missed_days(naive, _et(d=7, h=16), 7) == 2


# --- evaluate -------------------------------------------------------------------------------


def test_evaluate_splits_stale_and_alertable():
    rows = [
        _row(_et(d=7, h=8)),                                   # fresh
        _row(_et(d=6, h=8), unit_id="u2", unit_number=44911),  # 1 missed: stale, no alert
        _row(_et(d=4, h=8), unit_id="u3", unit_number=492043),  # 3 missed: alert
        _row(None, unit_id="u4", unit_number=295760),          # never: alert
    ]
    alerts, stale = wd.evaluate(rows, _et(d=7, h=16), alert_after=2)
    assert [r["unit_number"] for r in stale] == [44911, 492043, 295760]
    assert [r["unit_number"] for r in alerts] == [295760, 492043]  # most-missed first


def test_alert_threshold_is_configurable():
    rows = [_row(_et(d=5, h=8))]
    alerts, stale = wd.evaluate(rows, _et(d=7, h=16), alert_after=3)
    assert stale and not alerts


# --- once-per-streak claim -------------------------------------------------------------------


def test_first_alert_claims():
    assert wd.is_fresh_claim(None, None, _et(d=5)) is True


def test_same_streak_does_not_reclaim():
    assert wd.is_fresh_claim(_et(d=7, h=15), _et(d=5), _et(d=5)) is False


def test_new_sync_rearms_the_claim():
    assert wd.is_fresh_claim(_et(d=7, h=15), _et(d=5), _et(d=8)) is True


def test_never_synced_alerts_once_then_waits_for_first_sync():
    assert wd.is_fresh_claim(_et(d=7, h=15), None, None) is False
    assert wd.is_fresh_claim(_et(d=7, h=15), None, _et(d=8)) is True


# --- stamp: coverage, not member rows ---------------------------------------------------------


def test_touch_units_synced_sql_covers_empty_units_and_rearms():
    # The stamp keys off unit ids (never member counts) and clears the alert claim so a
    # recovered unit's NEXT stale streak emails again. (SQL shape pinned; executed live.)
    import inspect

    from backend import db

    sql = inspect.getsource(db.touch_units_synced)
    assert "insert into unit_freshness" in sql
    assert "last_alerted_at = null" in sql and "alerted_for = null" in sql
    assert "members" not in sql.split("select u.id")[1].split("on conflict")[0]

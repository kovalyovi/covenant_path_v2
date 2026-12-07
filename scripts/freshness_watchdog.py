"""
Freshness watchdog — the INDEPENDENT check that every unit was updated today.

    python scripts/freshness_watchdog.py [--dry-run]

WHY THIS EXISTS (Nov 2026): the daily sync died in CI for ~3 weeks (Playwright install
on a new runner image) and nobody knew — every failure alert lived INSIDE daily_sync.py,
so a job that died before the script started could never fire one; the only other signal
was GitHub's red X, and leaders found out weeks later ("the app HASN'T BEEN UPDATING").

So this watchdog shares NOTHING with the sync: its own workflow
(freshness-watchdog.yml), its own minimal pip set (no Playwright, no requirements.txt),
its own runner pin. It reads the freshness stamps the sync writes
(`unit_freshness`, migration 0069 — falling back to `stakes.last_synced_at` for
pre-0069 units) and, when a unit has missed **2 or more daily updates in a row**, emails
the OWNER once per stale streak (per-stake aggregated into ONE email; the claim is the
unit's `last_alerted_at`/`alerted_for`, the claim_stale_notification pattern). A unit
that syncs again re-arms automatically. Paused stakes (stake_settings.sync_paused) and
stakes with no live credential are out of scope — they're off on purpose.

The owner address resolves: OWNER_EMAIL / REMINDER_OWNER env → app_settings.owner_email
→ first app_admins row. Mail goes through backend.mailer (Resend API with the verified
`membercovenantpath.org` From + SMTP fallback) — the same sender as every other app
email, so it lands in the inbox, not spam. Exit status: 0 when the check ran (stale or
not — stale is a report, not a crash); 1 only when the watchdog itself failed.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo root on path

from lcr_client.logging_setup import get_logger

logger = get_logger()
ET = ZoneInfo("America/New_York")
DEFAULT_DUE_HOUR = 7  # stake_settings.sync_hour_et default (migration 0030)


def missed_days(last_synced_at, now_et: datetime, due_hour: int) -> int:
    """Full daily updates missed as of `now_et`, for a unit last synced at
    `last_synced_at` (tz-aware) with a daily due time of `due_hour`:00 ET.

    A due date counts once its window has opened and no sync landed that ET date:
    dates strictly between the last-sync date and today, plus today once today's
    due time has passed. Never-synced = a huge sentinel (the caller words it)."""
    if last_synced_at is None:
        return 10 ** 6
    last = last_synced_at
    if last.tzinfo is None:  # a naive timestamp → assume the ET wall clock
        last = last.replace(tzinfo=ET)
    last_date = last.astimezone(ET).date()
    today = now_et.date()
    between = (today - last_date).days
    if between <= 0:
        return 0
    missed = between - 1  # full due dates strictly between last sync and today
    if now_et >= datetime.combine(today, time(due_hour), tzinfo=ET):
        missed += 1  # today's window opened and nothing landed
    return missed


def evaluate(rows: list[dict], now_et: datetime, alert_after: int) -> tuple[list[dict], list[dict]]:
    """Split unit rows into (alert_units, stale_units): stale = missed >= 1,
    alert = missed >= alert_after. Each returned row gains `missed`. Pure: rows are
    dicts {unit_number, unit_name, stake_name, stake_unit, last_synced_at, due_hour}."""
    stale, alerts = [], []
    for r in rows:
        m = missed_days(r.get("last_synced_at"), now_et, int(r.get("due_hour") or DEFAULT_DUE_HOUR))
        if m >= 1:
            row = {**r, "missed": m}
            stale.append(row)
            if m >= alert_after:
                alerts.append(row)
    alerts.sort(key=lambda r: (-r["missed"], r["stake_name"] or "", r["unit_name"] or ""))
    return alerts, stale


def _et_now() -> datetime:
    return datetime.now(ET)


def _load_rows(conn) -> list[dict]:
    """Every unit of every stake with a LIVE credential (paused stakes excluded here,
    not just flagged — the operator turned them off on purpose). Effective last sync:
    for a unit WITH member rows, the newest member row (ground truth — a sync whose
    payload yields zero members for the unit, e.g. a scope-limited token, does NOT
    refresh its data and must still alert); for an empty unit, the per-unit stamp,
    falling back to the stake's last good sync (pre-0069 rows)."""
    with conn.cursor() as cur:
        cur.execute(
            """select u.id, u.unit_number, u.name, s.id, s.unit_number, s.name,
                      coalesce(f.last_synced_at, s.last_synced_at),
                      coalesce(ss.sync_hour_et, %s), coalesce(ss.sync_paused, false),
                      (select count(*) from members m where m.unit_id = u.id),
                      (select max(m.updated_at) from members m where m.unit_id = u.id)
                 from units u
                 join stakes s on s.id = u.stake_id
                 left join unit_freshness f on f.unit_id = u.id
                 left join stake_settings ss on ss.stake_id = s.id
                where exists (select 1 from stake_credentials c
                               where c.stake_id = s.id and not c.revoked)
                order by s.unit_number, u.unit_number""", (DEFAULT_DUE_HOUR,))
        rows = []
        for (uid, unum, uname, sid, snum, sname, stamp, hour, paused,
             members, member_max) in cur.fetchall():
            if paused:
                continue
            last = member_max if (members and member_max is not None) else stamp
            rows.append({"unit_id": str(uid), "unit_number": unum, "unit_name": uname,
                         "stake_id": str(sid), "stake_unit": snum, "stake_name": sname,
                         "last_synced_at": last, "due_hour": hour, "members": members})
    return rows


def _owner_email(conn) -> str | None:
    to = os.environ.get("OWNER_EMAIL") or os.environ.get("REMINDER_OWNER")
    if to:
        return to.strip()
    try:
        with conn.cursor() as cur:
            cur.execute("select owner_email from app_settings where owner_email is not null limit 1")
            row = cur.fetchone()
            if row and row[0]:
                return row[0].strip()
            cur.execute("select email from app_admins order by created_at limit 1")
            row = cur.fetchone()
            return row[0].strip() if row and row[0] else None
    except Exception as exc:  # noqa: BLE001 — owner lookup must not kill the check
        logger.warning("owner email lookup failed: %s", exc)
        conn.rollback()
        return None


def is_fresh_claim(last_alerted_at, alerted_for, last_synced_at) -> bool:
    """Once-per-streak: claim only when never alerted for this streak, or when the unit
    synced again after the alerted anchor (a new streak — the sync's own stamp normally
    clears the claim first; this covers anchors written before that clearing existed)."""
    if last_alerted_at is None:
        return True
    if alerted_for is None:
        return last_synced_at is not None  # alerted when never-synced; a first sync re-arms
    return last_synced_at is not None and alerted_for < last_synced_at


def _alertable(conn, alerts: list[dict]) -> list[dict]:
    """The subset of alert units whose email is due NOW (once per streak — see
    is_fresh_claim). Read-only: a claim is only PERSISTED after the email actually
    sends, so a failed send never burns the streak (2026-12-07: Resend rejected an
    unverified From domain after the claim was written, and the alert was lost)."""
    out = []
    with conn.cursor() as cur:
        for r in alerts:
            cur.execute("select last_alerted_at, alerted_for from unit_freshness "
                        "where unit_id = %s", (r["unit_id"],))
            row = cur.fetchone()
            last_alerted_at, alerted_for = row if row else (None, None)
            if is_fresh_claim(last_alerted_at, alerted_for, r.get("last_synced_at")):
                out.append(r)
    return out


def _persist_state(conn, alerts: list[dict], *, mark_alerted: bool) -> None:
    """Write missed-day counters for every alert unit; with mark_alerted, also stamp
    the once-per-streak claim (call ONLY after a successful send)."""
    with conn.cursor() as cur:
        for r in alerts:
            cur.execute(
                """insert into unit_freshness (unit_id, stake_id, consecutive_missed_days,
                                               last_alerted_at, alerted_for, updated_at)
                   values (%s, %s, %s, %s, %s, now())
                   on conflict (unit_id) do update
                     set stake_id = excluded.stake_id,
                         consecutive_missed_days = excluded.consecutive_missed_days,
                         last_alerted_at = coalesce(excluded.last_alerted_at,
                                                    unit_freshness.last_alerted_at),
                         alerted_for = coalesce(excluded.alerted_for,
                                                unit_freshness.alerted_for),
                         updated_at = now()""",
                (r["unit_id"], r["stake_id"], min(r["missed"], 10 ** 6), None, None))
            if mark_alerted:
                cur.execute(
                    "update unit_freshness set last_alerted_at = now(), alerted_for = %s "
                    "where unit_id = %s",
                    (r.get("last_synced_at"), r["unit_id"]))
    conn.commit()


def _clear_counters(conn, healthy_ids: list[str]) -> None:
    if not healthy_ids:
        return
    with conn.cursor() as cur:
        cur.execute(
            "update unit_freshness set consecutive_missed_days = 0, updated_at = now() "
            "where unit_id::text = any(%s) and consecutive_missed_days <> 0", (healthy_ids,))
    conn.commit()


def _alert_html(claimed: list[dict], now_et: datetime, alert_after: int) -> tuple[str, str]:
    by_stake: dict[str, list[dict]] = {}
    for r in claimed:
        by_stake.setdefault(r["stake_name"] or str(r["stake_unit"]), []).append(r)
    n = len(claimed)
    subject = (f"Covenant Path — daily sync stale: {n} unit(s) missed "
               f"{alert_after}+ daily updates")
    app_url = os.environ.get("APP_URL", "https://app.membercovenantpath.org").rstrip("/")
    actions_url = "https://github.com/kovalyovi/covenant_path_v2/actions/workflows/daily-sync.yml"
    parts = [
        f"<p>The daily covenant-path sync has not updated <b>{n} unit(s)</b> for "
        f"<b>{alert_after} or more days in a row</b> (checked "
        f"{now_et.strftime('%Y-%m-%d %H:%M')} ET). Data in the app is frozen at each "
        f"unit's last good sync below.</p>"]
    for stake, units in by_stake.items():
        parts.append(f"<h3>{stake}</h3><ul>")
        for r in units:
            last = r.get("last_synced_at")
            if last is None:
                when = "never synced"
            else:
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                when = "last updated " + last.astimezone(ET).strftime("%Y-%m-%d %H:%M ET")
            missed = "2+" if r["missed"] >= 10 ** 6 else str(r["missed"])
            parts.append(
                f"<li><b>{r['unit_name']}</b> (unit {r['unit_number']}) — {when}, "
                f"{missed} daily update(s) missed, {r['members']} member(s) on file</li>")
        parts.append("</ul>")
    parts.append(
        f'<p>Check the <a href="{actions_url}">daily-sync runs</a> (a red run names the '
        f'failing step) or the <a href="{app_url}">app admin console</a> (Health / '
        f"Enrolled stakes). A stake whose Church session expired needs its leader to "
        f"re-authorize in <b>Settings → Sync settings</b>.</p>"
        f"<p style='color:#888;font-size:12px'>One email per stale streak: you will not "
        f"get another for these units until they sync again and then go stale anew. "
        f"Sent by the freshness watchdog (scripts/freshness_watchdog.py).</p>")
    return subject, "".join(parts)


def run(dry_run: bool = False) -> int:
    try:
        alert_after = int(os.environ.get("CP_FRESHNESS_ALERT_DAYS", "2"))
    except ValueError:
        alert_after = 2
    alert_after = max(alert_after, 1)
    from backend import db
    conn = db.connect()
    try:
        now_et = _et_now()
        rows = _load_rows(conn)
        alerts, stale = evaluate(rows, now_et, alert_after)
        healthy_ids = [r["unit_id"] for r in rows
                       if missed_days(r.get("last_synced_at"), now_et,
                                      int(r.get("due_hour") or DEFAULT_DUE_HOUR)) == 0]
        print(f"[watchdog] {now_et.strftime('%Y-%m-%d %H:%M ET')}: {len(rows)} units in "
              f"scope, {len(stale)} stale, {len(alerts)} at {alert_after}+ missed days")
        for r in stale:
            last = r.get("last_synced_at")
            print(f"[watchdog] stale: {r['stake_name']} / {r['unit_name']} "
                  f"({r['unit_number']}) missed={r['missed']} last={last}")
        if dry_run:
            print("[watchdog] dry-run: no counters written, no email sent")
            return 0
        claimed = _alertable(conn, alerts) if alerts else []
        _clear_counters(conn, healthy_ids)
        if claimed:
            from backend import mailer
            owner = _owner_email(conn)
            subject, html = _alert_html(claimed, now_et, alert_after)
            sent = False
            if owner:
                sent = mailer.send_email(owner, subject, html)
                print(f"[watchdog] alert email to owner: {'sent' if sent else 'FAILED'} "
                      f"({len(claimed)} units)")
            else:
                logger.error("freshness alert due but NO owner email is configured "
                             "(OWNER_EMAIL env / app_settings.owner_email / app_admins)")
            # The claim is persisted ONLY after a successful send — a failed send
            # leaves the streak unclaimed so the next run retries the email.
            _persist_state(conn, alerts, mark_alerted=bool(sent))
        elif alerts:
            _persist_state(conn, alerts, mark_alerted=False)
            # Logging for the admin console: one diagnostics row per stale stake.
            try:
                from backend import db as _db
                by_stake: dict[str, list[dict]] = {}
                for r in claimed:
                    by_stake.setdefault(r["stake_id"], []).append(r)
                for sid, units in by_stake.items():
                    _db.insert_diagnostics(conn, sid, "freshness_alert", {
                        "alerted_at": now_et.isoformat(), "email_sent": bool(sent),
                        "units": [{"unit": r["unit_number"], "name": r["unit_name"],
                                   "missed_days": min(r["missed"], 10 ** 6),
                                   "last_synced_at": (r["last_synced_at"].isoformat()
                                                      if r.get("last_synced_at") else None)}
                                  for r in units]})
            except Exception as exc:  # noqa: BLE001 — diagnostics must not mask the alert
                logger.warning("freshness diagnostics write skipped: %s", exc)
            if not sent and owner:
                return 1  # email attempted and failed → red run, visible in Actions
        return 0
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Per-unit daily-sync freshness watchdog")
    ap.add_argument("--dry-run", action="store_true",
                    help="evaluate + print only; writes nothing, sends nothing")
    args = ap.parse_args()
    try:
        return run(dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 — a watchdog failure must be a RED run, never silent
        logger.error("freshness watchdog failed: %s", exc)
        print(f"[!] freshness watchdog failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
